# Inkling lane — `recipes/inkling/`

Serving recipes for **Inkling** from Thinking Machines Lab on NVIDIA DGX Spark (GB10, SM121,
128 GB unified LPDDR5X per node). Two arms ship: two **Inkling 2 Mini** (26.4B total / 3.4B
active) routes — SGLang with IncoAI's DFlash2 drafter and llama.cpp over the **pi RL adapter's**
merged Q8_0 GGUF. The authored **Inkling 2 Small** TP4 probe (594B) retired to the attic on
2026-12-21 in batch `retire-abac56e6a401`. The 2026-12-01 checkpoint census material for the
pi-adapted LoRA now lives in this README (§The model / §Revision pins).

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [Arms](#arms)
- [The model](#the-model)
- [Revision pins](#revision-pins)
- [SGLang — `inkling-2-mini-nvfp4-dflash2-sglang.yaml`](#sglang--inkling-2-mini-nvfp4-dflash2-sglangyaml)
- [llama.cpp — `inkling-2-mini-pi-adapted-lora.yaml`](#llamacpp--inkling-2-mini-pi-adapted-lorayaml)
- [Declined updates](#declined-updates)
- [Caveats](#caveats)
- [Not yet measured](#not-yet-measured)
- [Attic index](#attic-index)

## Arms

| Recipe                                                  | Runtime  | Nodes (TP) | State                                    | Size                     | Flags | Model                                                    |
|:--------------------------------------------------------|:---------|:-----------|:-----------------------------------------|-------------------------:|:------|:---------------------------------------------------------|
| `inkling-2-mini-nvfp4-dflash2-sglang.yaml`              | SGLang   | 1 (TP=1)   | boot-verified + measured 2026-12-13      | 19.5GB + 0.99GB draft    | 🚀🧠  | [Model][thinkingmachines/Inkling-2-Mini]                 |
| `inkling-2-mini-pi-adapted-lora.yaml`                   | llama.cpp| 1          | booted 2026-12-01, measured 2026-12-02   | 27.82GB (merged Q8_0)    | 🧠🔧🦾 | [Adapter][harness-hub/Inkling-2-Mini-pi-adapted]         |

`zz-` keeps its explore-lane meaning here: a trial probe whose route is authored from source and
card evidence but has no boot receipt. Flags are defined in [Recipe Flags](../../README.md#recipe-flags);
🧠 marks a thinking channel, not a capability battery that passed.

## The model

Inkling 2 Mini is a **looped sparse MoE**: **26.4B total / 3.4B active**, 24 layers, 128 routed
experts top-8, and the core layers **6–17 run three times** per token — 48 layer visits — through a
**rank-64 cross-pass gate**. Apache-2.0 and ungated. The checkpoint is trained at a 1M-token context;
every Mini arm serves **131,072** of it (§Caveats). Vocab is 201,024 on a tiktoken tokenizer.

The official release is the only tier: **one 19,526,019,168 B mixed-quantization safetensors**
(routed experts NVFP4 in layers 0–19, MXFP8 in layers 20–23) plus a bundled **635,801,416 B DSpark
MTP draft head** (`mtp.safetensors`). There is no bf16 release. The model is multimodal — a
`mmproj-F16.gguf` projector (0.639 GB) exists — but no arm here wires vision (§Not yet measured).

**Pi-adapted LoRA (2026-12-01 checkpoint census).** A PEFT LoRA for `thinkingmachines/Inkling-2-Mini`:
`adapter_model.safetensors` 53,507,400 B plus an identical `vllm/adapter_model.safetensors`; repo
116,065,714 B of weights and card media, Apache-2.0 (VERIFIED). vLLM lists
`Inkling2LoopForConditionalGeneration` (base 26,388,646,440 params), so the serving route is vLLM
LoRA (`--enable-lora`) or llama.cpp with `harness-hub/Inkling-2-Mini-pi-adapted-GGUF` (Q8_0 27.82 GB
plus a 26.75 MB F16 LoRA) (VERIFIED). **Drift:** the lane's arms pin base `c9d02830`; the base repo
head moved to `fcd43a42` on 2026-11-30 22:50 UTC and the adapter card names no base revision
(VERIFIED, API `lastModified`). Fit: one node, lane **inkling**, TP1 like both shipped arms. Census
verdict: **arm now** — author the LoRA variant, then one 7-turn tool-calling trial (frozen queue
row `inkling-2-mini-pi-lora`). Census did not verify whether the adapter binds `c9d02830`, whether
llama.cpp applies the pi-adapted LoRA GGUF to the Q8_0 GGUF, or any throughput (no boots).

Inkling 2 Small is the same family at 594.05B text+vision plus a 1.71B MTP head, 48 layers at hidden
4608, 384 routed experts top-8, 1M positions; its vendor ModelOpt mix is 366.47 GiB of files. It is
the only arm here that does not fit one node.

## Revision pins

| Repo | Pin | Why |
|---|---|---|
| `thinkingmachines/Inkling-2-Mini` | `c9d02830` | DFlash2 SGLang target; the shared pool carries it |
| `harness-hub/Inkling-2-Mini-pi-adapted-GGUF` | `610e917b` | merged Q8_0, 27.82 GB |
| `harness-hub/Inkling-2-Mini-pi-adapted` | — | adapter repo 116,065,714 B; the arm does not load it (see below) |
| `incoai/Inkling-2-Mini-DFlash2` | `4f9088ea` | DFlash2 drafter for the SGLang arm |
| `thinkingmachines/Inkling-2-Small` | `4d564489` | the 24-shard body the TP4 fit math is built on |

The adapter card names no base revision, which is why the PI arm serves the adapter repo's merged
GGUF instead of binding a PEFT adapter to a pin.

## Routes

### SGLang — `inkling-2-mini-nvfp4-dflash2-sglang.yaml`

| | |
|---|---|
| engine | `lmsysorg/sglang:inkling-2-mini@sha256:efac853b46811ccb760545b7b29e7119bdf907537ccf6e863fac3011fe8b98de` — vendor prebuilt image; Inkling support is on SGLang `main` only (sgl-project/sglang#51926) |
| model | `thinkingmachines/Inkling-2-Mini` at `model_revision: c9d02830…`; `served_model_name` is the literal repo id |
| shape | TP1 / EP1, `--attention-backend fa4`, `--page-size 128`, `--dtype bfloat16`, `--mem-fraction-static 0.45`, `max_model_len: 131072` |
| draft | `incoai/Inkling-2-Mini-DFlash2` at `4f9088ea…` — 495M bf16, 989,975,616 B, block 8, selector rank 256, target taps 5/23/41/48; `DFLASH` at 8 draft tokens with FA4 for target and draft |
| pre_exec | seeds the cached drafter's `refs/main` and applies the drafter repo's `sglang_inkling_dflash2.py` in place; fails closed on a missing snapshot |
| boot + measured | **2026-12-13** (`rcpt-04d307726cb6`): healthy, OOM clean, TTR 392 s; C1 54.4, C2 80.6, C5 132.6, C10 191.7 t/s (2048-token prompt / 128-token decode, two legs, ten samples per rung); quality 12/12 with contract, BFCL, hard, house and needle all 1.0 |

**Context is a memory budget, not a trained-window limit.** With 48 layer visits per token, 8 KV heads
x 128 `head_dim` in bf16, one token costs ~192 KiB, so the full 1M window would need ~192 GB of KV.
The granted pool already covers 131,072 with headroom, so raising `max_model_len` is a knob, not a
re-size — but any value above 131,072 is unmeasured here.

**Serving notes.** `--reasoning-parser inkling` splits the thinking block into `reasoning_content`;
`--tool-call-parser inkling2` is wired. `--enable-multimodal` is present, but vision is not wired
through a projector and no image request has been served.

**Pinned-image A/B (2026-12-12).** In an ABBA against the previous `bc811ac7` digest, the shipped
`efac853b` digest measured C1 52.6, C2 79.4, C5 136.1, C10 190.7 t/s (−2.5% to +5.2%; C2
marginally over the 5% pair tolerance in the candidate's favor, decode-only, no regression), with
quality 12/12, OOM clean and TTR 223 s. The 2026-12-13 receipt above is the newer measurement.

### llama.cpp — `inkling-2-mini-pi-adapted-lora.yaml`

`harness-hub/Inkling-2-Mini-pi-adapted` is a **PEFT LoRA** on Inkling-2-Mini:
`adapter_model.safetensors` 53,507,400 B plus an identical `vllm/` copy, repo 116,065,714 B,
Apache-2.0. The card reports +14.6 points pass@3 on Terminal-Bench 2.1 at a 1 h budget; nothing
in this lane has reproduced that.

**What the arm serves, and why.** The adapter repo publishes no base revision, so a PEFT adapter
bound to either lane pin would be a guess. The arm serves the repo's **merged Q8_0 GGUF**
(27,820,099,264 B, `harness-hub/Inkling-2-Mini-pi-adapted-GGUF:Q8_0`): the merge baked in whatever
base the adapter was trained on, with no `--lora` flag or PEFT load to get wrong. The merged Q8_0
carries the base's embedded chat template and the card's default reasoning effort (high).

**Engine pin.** The recipe pins `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261208@sha256:54a20333…`,
a CUDA 13.5.0 rebuild carrying llama.cpp `b80ec40d09` (2026-11-29; 234 commits past
ggml-org/llama.cpp#32704, the `inkling2_loop` re-share of loop slots after the scale pass). Every
earlier registry llama.cpp build predates the architecture and would die in model load.

**Shape.** `llama-server`, `--ctx-size 131072`, `--parallel 10`, `--kv-unified`, all layers on GPU,
`--jinja`, `--load-mode none`, `--reasoning-format deepseek`, sampling `temperature 1.0`, `top_p 1.0`,
`top_k 0`.

**Booted 2026-12-01 on `.34`:** the merged GGUF answered a chat turn from the cached `-hf` (llama.cpp
logs `get_repo_commit: HTTPS is not supported` on `-hf` and still resolves from the cache).

**Measured 2026-12-02 on `.33`:** the concurrency ladder at 131,072 ctx gives **pp2048 832.1 · 762.2
· 631.2 · 545.6 t/s** and **tg128 32.1 · 40.6 · 45.3 · 34.4 t/s** at c1/2/5/10, and the standard
15-scenario tool-eval-bench (temperature 0, 8 turns) scored **30/30, 100%, five stars** — every
category A–E clean, median turn 3.87 s. Ten slots are served, not just admitted: tg peaks at c5 and
the c10 cell still holds 34.4. The adapter-vs-base delta is still open and the card's Terminal-Bench
claim is untested.

## Declined updates

### Update finding `eec01850f64b` — `Pentium95/Inkling-2-Mini-W4A16-g128-gptq` (declined 2026-12-23)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `Pentium95/Inkling-2-Mini-W4A16-g128-gptq` (observed
HF API head sha `e1d2e9cc85eab2e02552a3c0f0acb283f310f874`, lastModified `2026-12-23T14:58:48Z`;
ungated, Apache-2.0). It is **not adopted**:

| item | evidence |
|---|---|
| runtime / patch | the card says the checkpoint is made for HyperInkling and "needs that patch to load; stock vLLM does not know the expert format" (patched vLLM PRs #69028, #69165 and #70581). The lane's pinned `lmsysorg/sglang:inkling-2-mini@sha256:efac853b46811ccb760545b7b29e7119bdf907537ccf6e863fac3011fe8b98de` image has no HyperInkling/patched-vLLM loader, so repinning would make this SGLang arm unservable. |
| hardware | the card targets one RTX 3090/3090 Ti only ("no other GPU generation, no multi-GPU"), not the lane's GB10 target. |
| checkpoint kind | INT4 group-128 asymmetric GPTQ/AWQ-packed routed experts (layers 0-19 and 20-23) for Marlin, not the lane's vendor NVFP4+MXFP8 target; HyperInkling additionally converts attention/LM head/embeddings to INT8 g128 at load time, so weights and serving path differ. |
| drafter / receipt pairing | the repo bundles its own DSpark `mtp.safetensors` drafter rather than qualifying the lane's `incoai/Inkling-2-Mini-DFlash2@4f9088ea…` DFLASH pairing, and adopting it would orphan the 2026-12-13 boot/measurement receipt (`rcpt-04d307726cb6` / `rcpt-0adcfab4e41f`). |
| quality | the card reports lower tool-call exact accuracy (0.615 vs 0.710 original). |
| revision pin | the observed HF API head sha `e1d2e9cc85eab2e02552a3c0f0acb283f310f874` is recorded only on the tombstone as the declined repo's identity, not adopted as a `model_revision`; the live pin remains `c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged and still pins
`thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195` with container
`lmsysorg/sglang:inkling-2-mini@sha256:efac853b46811ccb760545b7b29e7119bdf907537ccf6e863fac3011fe8b98de`.
An archival tombstone at
[`attic/inkling/zz-declined-pentium95-inkling-2-mini-w4a16-g128-gptq.yaml`](../../attic/inkling/zz-declined-pentium95-inkling-2-mini-w4a16-g128-gptq.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `951cfc1b9bfa` — `wallawalla47/Inkling-2-Mini-Infernix` (declined 2026-12-21)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `wallawalla47/Inkling-2-Mini-Infernix` (observed
HF API snapshot sha `1cc2eeb8a222e1a46bfe1002fc741192c3484b3d3`, observed 2026-12-21). It is
**not adopted**:

| item | evidence |
|---|---|
| format / engine | `library_name: infernix`, `inference: false`, tags including `infernix`, `blackwell` and `rtx-5090`; the repo ships a single `.infernix` container (`Inkling-2-Mini-Infernix.infernix`, 20,287,047,912 B) plus its `.infernix.conversion.json`, a drafter `.infernix` (`drafter/Inkling-2-Mini-DFlash2-NVFP4-MLP-Infernix.infernix`), and `config.json` — no safetensors shards, tokenizer or processor files. The card says it is packed for Infernix, a separate C++/CUDA engine (GitHub `main` at `a487ad24f` or later, or a Windows release after 2026.11.20), that `config.json` is not read by Infernix, and that the artifact is launched with `infernix-serve.exe`. |
| runtime support | Sparkrun has no `infernix` runtime or plugin, and the lane's pinned `lmsysorg/sglang:inkling-2-mini@sha256:efac853b46811ccb760545b7b29e7119bdf907537ccf6e863fac3011fe8b98de` image has no `.infernix` loader, so repinning would make this SGLang arm unservable. |
| receipt / drafter pairing | adopting it would replace the lane's boot-verified target `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195` and orphan the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`) and the `incoai/Inkling-2-Mini-DFlash2@4f9088ea…` drafter pairing. |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed Hugging Face snapshot sha `1cc2eeb8a222e1a46bfe1002fc741192c3484b3d3` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged and still pins
`thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. An archival tombstone at
[`attic/inkling/zz-declined-inkling-2-mini-infernix.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-infernix.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `dde2f0427fa2` — `mkurman/Inkling-2-Mini-llama-prune-38` (declined 2026-12-18)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `mkurman/Inkling-2-Mini-llama-prune-38` (observed
HF API sha `453fce6330f9f45c6ceaa13a898e2381025a80df`, lastModified 2026-12-18T21:19:09Z, 0
downloads). It is **not adopted** — it is an expert-pruned derivative, not a newer quantisation of
the pinned weights:

| item | evidence |
|---|---|
| checkpoint kind | a REAP expert-pruned derivative of `thinkingmachines/Inkling-2-Mini`: routed experts cut 128 → 80, total parameters 26.4B → 17.21B, zero-shot pruned via llama-pruning. The native NVFP4/MXFP8 tensors are sliced rather than requantised, so this is a narrower model, not a re-quantisation of the pinned weights. |
| upstream / pin mismatch | the repo is derived from `thinkingmachines/Inkling-2-Mini`, not the lane's boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`; adopting it would replace that target pin and invalidate the 2026-12-13 boot and measurement receipt `rcpt-04d307726cb6`. |
| drafter pairing | the lane's `incoai/Inkling-2-Mini-DFlash2@4f9088ea` drafter is trained and measured against the 128-expert target; swapping in an 80-expert target would break that DFLASH pairing. |
| evaluation | the card reports only a partial evaluation (MMLU-50 68.0% overall, 34/37 completed), not a full quality comparison against the pinned target. |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed Hugging Face snapshot sha `453fce6330f9f45c6ceaa13a898e2381025a80df` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged and still pins
`thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. An archival tombstone at
[`attic/inkling/zz-declined-mkurman-inkling-2-mini-llama-prune-38.yaml`](../../attic/inkling/zz-declined-mkurman-inkling-2-mini-llama-prune-38.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `6f54f81cd9eb` — `SourceHat-Labs/Inkling-2-Mini-EXL3-3.03bpw-abliterated` (declined 2026-12-16)

The `D:newer-quantization` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for the third-party EXL3 pack
`SourceHat-Labs/Inkling-2-Mini-EXL3-3.03bpw-abliterated`. It is **not adopted**:

| item | evidence |
|---|---|
| runtime | the Hugging Face card calls the pack a weight-only checkpoint and requires an Inkling-aware runtime for the fixed three-pass decoder, EXL3 experts, vision, and native DSpark; the runtime is not included, and stock Transformers and ExLlamaV3 cannot load it directly. No CUDA/SGLang Inkling EXL3 path exists in this tree: the only in-tree EXL3 engine is the GLM-specific TensorFold image, and the Small route above already notes that third-party EXL3 Inkling packs need an unproven custom runtime, not vLLM or SGLang (compare the Ornith ExLlamaV3 rejection: no CUDA/SGLang path on this stack). |
| base revision | it is an abliterated derivative of base revision `ed40e7da…`, not the lane's boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`, so it would break the `incoai/Inkling-2-Mini-DFlash2` drafter pairing and the 2026-12-12 boot and measurement receipt for this arm. |
| revision pin | the finding carries no resolved 40-character `model_revision`. |
| quantization | the proposal replaces the vendor NVFP4+MXFP8 target on an `nvfp4` SGLang recipe with a different quantization format. |
| license | Apache-2.0 with the Thinking Machines Acceptable Use Policy cited on the source — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-exl3-3.03bpw-abliterated.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-exl3-3.03bpw-abliterated.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `9373c1ba0328` — `Wa1k3r/Inkling-2-Mini-8Q-RCO-GPTQ` (declined 2026-12-16)

The `D:newer-quantization` finding is a tag false positive: the Hugging Face card reports
`library_name=gguf` and an 8-bit Q8_0 pack, not a newer NVFP4 SGLang quantization. The
`nvfp4` tag is inherited from the base model. The proposal is **not adopted**:

| item | evidence |
|---|---|
| runtime | the pack targets the third-party LexiSuite/lexi-engine Vulkan/Radeon runtime (`lexi-engine --backend vulkan -m …gguf`; tags `q8_0`, `lexiengine`, `vulkan`, `radeon`, `rx-7900-xtx`; explicitly not a wrapper around llama.cpp or vLLM). That runtime is not installed in this tree, and the lane arm is an SGLang CUDA route with the vendor `lmsysorg/sglang:inkling-2-mini@sha256:efac853b…` image. |
| quantization / format | an 8-bit Q8_0 GGUF (18.26 GB), not the vendor NVFP4+MXFP8 weight format the SGLang recipe loads with `--dtype bfloat16`; swapping the pack in would break the SGLang load. |
| hardware target | a 24 GB Radeon GPU (RX 7900 XTX class) over Vulkan, not the lane's NVIDIA GB10 CUDA node (SM121, `--attention-backend fa4`). |
| base revision / drafter pairing | the pack is derived from `thinkingmachines/Inkling-2-Mini` but would replace the lane's boot-verified target `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195` paired with `incoai/Inkling-2-Mini-DFlash2@4f9088ea…`; adopting it would break the DFlash2 pairing and discard the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`). |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed Hugging Face snapshot sha `6da574969048f1e56068c0e9641a3b8275e8146e` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-8q-rco-gptq.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-8q-rco-gptq.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `6a4d30a1471b` — `Xylolabs/Inkling-2-Mini-MLX` (declined 2026-12-16)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for the Apple MLX build
`Xylolabs/Inkling-2-Mini-MLX`. It is **not adopted**:

| item | evidence |
|---|---|
| runtime | the Hugging Face card is an Apple MLX build (`library_name: mlx`) with only `native/` and `q8/` MLX safetensors; its README requires an unmerged `mlx-lm` branch (PR 2086) and `mlx_lm.generate`. This lane serves a CUDA/NVFP4 target on `lmsysorg/sglang:inkling-2-mini` with FA4 and the `incoai/Inkling-2-Mini-DFlash2` drafter, and there is no MLX runtime path in tree. |
| format | the repo is explicitly built "without the MTP drafter" and has no DFlash2 speculative-decoding support, so it cannot serve this `nvfp4` SGLang arm with speculative decoding. |
| base revision | it is a quantized derivative of `thinkingmachines/Inkling-2-Mini`, not the lane's boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`, so adopting it would invalidate the drafter pairing and the 2026-12-13 boot and measurement receipt for this arm. |
| revision pin | the finding carries no resolved 40-character `model_revision` (the repo sha `9ce35501…` is not adopted). |
| license | Apache-2.0 with the Thinking Machines Acceptable Use Policy cited on the source — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-mlx.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-mlx.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `87cc226b2a20` — `Wa1k3r/Inkling-2-Mini-LexiSuite-AIO-Image` (declined 2026-12-16)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `Wa1k3r/Inkling-2-Mini-LexiSuite-AIO-Image`
(HF sha `6fb5e9646bcff0629fdafd24102828ae8bd1b6d2`). It is **not adopted**:

| item | evidence |
|---|---|
| artifact | this is not a model checkpoint: `config.json` declares `kind: "usb-image"`, and the main artifact is `LexiSuite-d85535a-inkling-developer.img.xz`, a 19.2 GB compressed LexiSuite Developer OS image for RDNA3 / RX 7900 XTX with LexiEngine. |
| bundled model | the model inside is a Q8_0/RCO-GPTQ GGUF from `Wa1k3r/Inkling-2-Mini-8Q-RCO-GPTQ`, not an SGLang-loadable NVFP4+MXFP8 checkpoint, and it is not paired with `incoai/Inkling-2-Mini-DFlash2`. |
| revision pin | the finding carries no resolved 40-character SGLang checkpoint `model_revision`. |
| hardware / runtime | a standalone USB OS image targeting RDNA3/Vulkan does not map to a GB10 SM121 SGLang serve in this lane. |
| license | comes under a separate LexiSuite license, not the lane's Apache-2.0 model terms — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-lexisuite-aio-image.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-lexisuite-aio-image.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `0313e74f1578` — `naiss-se/hemma-inkling-2-mini-v0.6` (declined 2026-12-16)

The `D:newer-quantization` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `naiss-se/hemma-inkling-2-mini-v0.6`. It is **not
adopted**; it is not a newer quantization of the pinned weights:

| item | evidence |
|---|---|
| checkpoint kind | the Hugging Face card and `checkpoint_provenance.json` describe a Swedish post-trained RL intermediate checkpoint (v0.6, step 160 of 240), not a requantization of the vendor model. |
| attention weights | its attention weights were trained/modified: 96 attention projection tensors were copied from the merged step-160 export. |
| upstream revision | its provenance pins upstream revision `fcd43a4241eb71e9f56f5f4d4bb125438cc613d9`, which differs from the lane's boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. |
| evaluation | the card states evaluation is pending and speculative decoding and image inputs are unqualified. |
| license | Apache-2.0 — recorded, not a blocker. |
| drafter pairing | adopting it would replace the vendor NVFP4+MXFP8 target, invalidate the `incoai/Inkling-2-Mini-DFlash2` drafter pairing, and orphan the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`). |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-hemma-inkling-2-mini-v0.6.yaml`](../../attic/inkling/zz-declined-hemma-inkling-2-mini-v0.6.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `e3720b866dd5` — `naiss-se/hemma-inkling-2-mini-v0.5` (declined 2026-12-16)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `naiss-se/hemma-inkling-2-mini-v0.5`. It is **not
adopted**:

| item | evidence |
|---|---|
| behavior change | the repo is not a newer quantization of the lane's target but a Swedish post-trained GRPO derivative that merges/retrains the 162 attention projections (q/k/v/o) of `thinkingmachines/Inkling-2-Mini` while preserving its NVFP4/MXFP8 experts, so it changes model behavior and serving language rather than refreshing bytes for the same model. |
| base revision | the card carries no pinned base revision (a `base_model` tag only), so it cannot be tied to the lane's boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195` and would invalidate the `incoai/Inkling-2-Mini-DFlash2` drafter pairing (`4f9088ea66c21f2b99ed657d1941c306b03e84d2`) and the 2026-12-13 measurement and quality receipts. |
| runtime | it serves via vLLM with `--trust-remote-code` and a native 7-token DSpark `mtp.safetensors` drafter (single-shard weights layout), incompatible with this lane's SGLang day-0 image and DFlash2 pairing. |
| revision pin | the finding carries no resolved 40-character `model_revision`. |
| license | Apache-2.0, recorded (not a blocker); observed repo sha `e68f894f41ce8938abd32f0170cb22a9b5fffef7` of 2026-12-16. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-hemma-inkling-2-mini-v0.5.yaml`](../../attic/inkling/zz-declined-hemma-inkling-2-mini-v0.5.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding 38f0faf6a012 — `johnlockejrr/Inkling-2-Mini-GGUF` (declined 2026-12-17)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `johnlockejrr/Inkling-2-Mini-GGUF`. It is **not
adopted**; it is a tag false positive:

| item | evidence |
|---|---|
| runtime / format | a third-party GGUF pack whose siblings are `Inkling-2-Mini-UD-Q4_K_XL.gguf` (main), `dspark-Inkling-2-Mini-Q8_0.gguf` and `mmproj-F16.gguf`, with a `gguf` tag and the llama.cpp/Loom conversion path. It is a Q4_K_XL GGUF, not an NVFP4 SGLang weight pack; the `nvfp4`/`modelopt` tags are inherited from the base model, and it cannot load under the lane's SGLang arm. |
| base revision / drafter pairing | it is a derivative of `thinkingmachines/Inkling-2-Mini`, not the lane's boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`; adopting it would break the `incoai/Inkling-2-Mini-DFlash2` drafter pairing (`4f9088ea66c21f2b99ed657d1941c306b03e84d2`) and orphan the 2026-12-13 boot and measurement receipt (`rcpt-0adcfab4e41f`). |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed snapshot sha `6426df8aee9418e291d1251748eff93c505ccf36` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-gguf.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-gguf.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `3ef84ef3cb66` — `HadrianLabs/Inkling-2-Mini-Hadrian-Aether` (declined 2026-12-17)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for
`HadrianLabs/Inkling-2-Mini-Hadrian-Aether` (observed repo sha
`35aa566d2cb2e096b100d0bfeca3256494da0736`, 2026-12-17). It is **not adopted**:

| item | evidence |
|---|---|
| format / engine | the repo ships custom `.aether` (AETHERMF v2) packs (`Hadrian-Inkling-2-Mini-NVFP4.aether`, 17,681,192,731 B, sha256 `2516d3cad3196b51e0cf1b112c1093c1fefc626b5e04b2836c525432e74a200e`) for the separate Hadrian Aether engine (MIT, built with `-DAETHER_MODELS="qwen4exp;deepseek41;inkling2"`), not safetensors loadable by this lane's pinned `lmsysorg/sglang:inkling-2-mini` image. The card says it will not run in llama.cpp/SGLang and requires Blackwell sm_120/sm_121. |
| quantization | not a byte-equivalent requantisation: L0-L19 stay release-native NVFP4 while the L20-L23 BF16 coda is re-quantised with 3-pass Hessian-weighted NVFP4 (activation-weighted MSE changed), with the DFlash2 drafter and vision tower embedded inside one pack. |
| base revision / drafter pairing | `base_model` is pinned only by tag, carrying no upstream `thinkingmachines/Inkling-2-Mini` revision matching the lane's pin `c9d028302cd0f035fdf8e7e91f089a4ce94d2195`; adopting it would replace the vendor NVFP4+MXFP8 target, invalidate the `incoai/Inkling-2-Mini-DFlash2` drafter pairing (`4f9088ea66c21f2b99ed657d1941c306b03e84d2`), and orphan the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`). |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed repo sha `35aa566d2cb2e096b100d0bfeca3256494da0736` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-hadrian-aether.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-hadrian-aether.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `0f0bfe0c3300` — `shardiolabs/Inkling-2-Mini-NVFP4-FP8` (declined 2026-12-17)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `shardiolabs/Inkling-2-Mini-NVFP4-FP8`
(observed Hugging Face API head sha `c10f4071be987fb638a5363bdc48f4f01b10a309`, last modified
2026-12-17; its card's download example cites `f3a7d6f69777e2713adaffbda1460581b1dabf60`, which
is not adopted). It is **not adopted**:

| item | evidence |
|---|---|
| runtime / patch | the card states it modifies 144 attention matrices to E4M3FN with 144 new FP32 dequantisation scales and requires a three-file SGLang patch (`+81/-13`). The lane's pinned vendor image `lmsysorg/sglang:inkling-2-mini@sha256:efac853b46811ccb760545b7b29e7119bdf907537ccf6e863fac3011fe8b98de` does not carry that patch, so the checkpoint is not a drop-in swap on this arm. |
| drafter pairing | the card supports the pack only with its own DSpark gamma-7/block-8 drafter, not the lane's `incoai/Inkling-2-Mini-DFlash2@4f9088ea…` DFLASH pairing (receipt `rcpt-04d307726cb6`). |
| quality | the card reports lower HumanEval than original-weight SGLang, so the swap regresses quality on the lane's measured axes. |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed API sha `c10f4071be987fb638a5363bdc48f4f01b10a309` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged and still pins
`thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. An archival
tombstone at [`attic/inkling/zz-declined-shardiolabs-inkling-2-mini-nvfp4-fp8.yaml`](../../attic/inkling/zz-declined-shardiolabs-inkling-2-mini-nvfp4-fp8.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `845e2b8296e0` — `1bit-MONSTER/Inkling-2-Mini-NVFP4-MXFP8-loom` (declined 2026-12-17)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for
`1bit-MONSTER/Inkling-2-Mini-NVFP4-MXFP8-loom` (observed Hugging Face snapshot sha
`7428ea156ff95288c079297929cd4c219fbf4ddc`, observed 2026-12-17). It is **not adopted**:

| item | evidence |
|---|---|
| runtime / format | the repo is an AMD Loom-format card (`library_name: hrx-loom`, `loom-serve`, `strix-halo`, `gfx1151`; files `weights.loom`, `head_weights.loom`, `program/*.loom`), not a newer vendor NVFP4+MXFP8 SGLang checkpoint. Its weights are not safetensors loadable by the lane's pinned `lmsysorg/sglang:inkling-2-mini@sha256:efac853b46811ccb760545b7b29e7119bdf907537ccf6e863fac3011fe8b98de` image. |
| base revision / drafter pairing | the pack is not paired with the lane's `incoai/Inkling-2-Mini-DFlash2@4f9088ea…` DFLASH drafter; adopting it would replace the boot-verified `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195` pin and invalidate the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`). |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed snapshot sha `7428ea156ff95288c079297929cd4c219fbf4ddc` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged and still pins
`thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-nvfp4-mxfp8-loom.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-nvfp4-mxfp8-loom.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `543194136efa` — `mkurman/Inkling-2-Mini-llama-prune-38-text` (declined 2026-12-18)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for
`mkurman/Inkling-2-Mini-llama-prune-38-text` (observed Hugging Face snapshot sha
`0edbb7fc2f107ecfc5125e2649f7464b67b0de62`, observed 2026-12-18). It is **not adopted**:

| item | evidence |
|---|---|
| format / architecture | not a newer quantisation of the pinned 26.4B model but a structurally different derived checkpoint: 80/128 experts REAP-pruned (16.89B, `pruned`/`expert-pruning`/`reap` tags), text-only with the vision tower stripped (`model.visual.*` removed), served via vLLM >= 0.35.0 / transformers >= 5.23.0, and still NVFP4/MXFP8. |
| drafter / receipt incompatibility | the lane's SGLang command passes `--enable-multimodal`, and the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`) plus the `incoai/Inkling-2-Mini-DFlash2@4f9088ea…` DFLASH drafter pairing are for the 26.4B full model; swapping in the pruned text-only vLLM checkpoint would break serving and orphan that receipt. |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed snapshot sha `0edbb7fc2f107ecfc5125e2649f7464b67b0de62` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged and still pins
`thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-llama-prune-38-text.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-llama-prune-38-text.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `ac50fa348733` — `kindlingai/inkling-2-mini-exlr8-k2-k3-k4` (declined 2026-12-21)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for
`kindlingai/inkling-2-mini-exlr8-k2-k3-k4` (observed Hugging Face snapshot sha
`c4903fc981dcf2968a0022769d61258ab0426d6b`, observed 2026-12-21). It is **not adopted**:

| item | evidence |
|---|---|
| runtime / format | the repo is an `exlr8` (EXL3-derived trellis, `library_name: trellis`, tags `exlr8`/`exl3`) pack served by kindlingai's custom `gr8`/`tesserax` CUDA engine, not an SGLang-loadable NVFP4+MXFP8 checkpoint. Its weights are `experts/exlr8-layer-*.k{2,3,4}.safetensors`, so swapping it into the lane's pinned `lmsysorg/sglang:inkling-2-mini@sha256:efac853b46811ccb760545b7b29e7119bdf907537ccf6e863fac3011fe8b98de` image cannot load. |
| drafter pairing | it bundles a Q4_0 DFlash2 drafter instead of the lane's `incoai/Inkling-2-Mini-DFlash2@4f9088ea…` BF16 DFLASH pairing; adopting it would orphan the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`). |
| base revision | base revision matches the lane pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`, but the engine and drafter incompatibility still prevent adoption. |
| revision pin | observed Hugging Face snapshot sha `c4903fc981dcf2968a0022769d61258ab0426d6b`, recorded on the tombstone. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged and still pins
`thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. An archival
tombstone at [`attic/inkling/zz-declined-kindlingai-inkling-2-mini-exlr8.yaml`](../../attic/inkling/zz-declined-kindlingai-inkling-2-mini-exlr8.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `4922c83a6afc` — `elvezjp/Inkling-2-Mini-ELVEZ-NVFP4-gguf` (declined 2026-12-16)

The `D:newer-quantization` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for the third-party GGUF pack
`elvezjp/Inkling-2-Mini-ELVEZ-NVFP4-gguf`. It is **not adopted**:

| item | evidence |
|---|---|
| gated access | the Hugging Face repo is gated (`gated: auto`); its raw README returns HTTP 401, and the tree exposes only GGUF files (4 downloads, 0 likes). |
| format | it is a third-party single-file 18.97 GB GGUF re-quantisation tagged `metal`/`ixv`, not the vendor NVFP4+MXFP8 SGLang checkpoint. The recipe's SGLang command expects the vendor checkpoint; replacing it would also change quantization format and runtime path, matching the failure class already declined for finding `6f54f81cd9eb`. |
| base_model relation | the GGUF is a quantized re-quantisation derived from `thinkingmachines/Inkling-2-Mini`; its HF API repo sha is `19aec855658d87dc327d1bc10b7697bde0c87565`, but no base-model 40-character revision is resolvable behind gating. |
| drafter pairing and receipt | swapping it would break the `incoai/Inkling-2-Mini-DFlash2` drafter pairing and the 2026-12-13 boot and measurement receipt (`rcpt-04d307726cb6`) on the boot-verified `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195` pin. |
| revision pin | the finding carries no resolved base-model 40-character `model_revision`; the HF API repo sha above is recorded only as the declined repo's identity, not adopted. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-inkling-2-mini-elvez-nvfp4-gguf.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-elvez-nvfp4-gguf.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `1971d4f062ac` — `naiss-se/hemma-inkling-2-mini-v0.7` (declined 2026-12-16)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for `naiss-se/hemma-inkling-2-mini-v0.7`. It is
**not adopted**:

| item | evidence |
|---|---|
| fine-tune vs requant | the Hugging Face card describes a Swedish GRPO/RLVR post-train of `thinkingmachines/Inkling-2-Mini` — LoRA adapters (`q/k/v/o_proj`) merged into BF16 attention and re-assembled with 176 frozen native NVFP4/MXFP8 MoE expert tensors (1,068 trained BF16 keys). It keeps the same native NVFP4/MXFP8 layout, so it is a fine-tuned derivative, not a newer quantisation of the boot-verified pin. |
| served-model identity | adopting it would change the served model identity while the recipe keeps `served_model_name: thinkingmachines/Inkling-2-Mini`, invalidating the 2026-12-13 receipt (`rcpt-04d307726cb6`) and the boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`. |
| runtime | its card requires vLLM `--trust-remote-code`, whereas this arm serves SGLang with the IncoAI DFlash2 drafter; it is not compatible with the DFlash2 SGLang route. |
| revision pin | repo sha `291b8aa75c3d5f5f159b8cfaa9b1ba343cbc55bb`; the finding carries no resolved 40-character `model_revision`. |
| license | inherits upstream Apache-2.0 terms — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-hemma-inkling-2-mini-v0.7.yaml`](../../attic/inkling/zz-declined-hemma-inkling-2-mini-v0.7.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `dc5902d9bbc2` — `palimpsest-ai/Inkling-2-Mini-palimpsest-NVFP4` (declined 2026-12-16)

The `D:newer-quantization` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for
`palimpsest-ai/Inkling-2-Mini-palimpsest-NVFP4@abc22472`. It is **not adopted**:

| item | evidence |
|---|---|
| derivative, not a quant refresh | it is a refusal-ablated (`heretic`/`abliteration`) derivative (six directions removed at 48 layer steps, hacking/cybersecurity-prioritised), not a plain NVFP4 quantisation. |
| quality | unreviewed regressions (MMLU-Pro ~5 points and AIME ~17 points below base), with no measurements on images, agent/tool use, coding or long context. |
| shipped arm | the official `thinkingmachines/Inkling-2-Mini` checkpoint already ships mixed NVFP4+MXFP8 and the arm is boot-verified at `c9d028302cd0f035fdf8e7e91f089a4ce94d2195` with a 2026-12-12 measured receipt paired to `rcpt-0adcfab4e41f`; swapping to this derivative would change model behaviour and invalidate the receipt and A/B pair. |
| revision pin | observed candidate revision `abc22472`; the finding carries no resolved 40-character `model_revision`. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at [`attic/inkling/zz-declined-palimpsest-inkling-2-mini-nvfp4.yaml`](../../attic/inkling/zz-declined-palimpsest-inkling-2-mini-nvfp4.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

## Caveats

**Thinking tokens can consume a short `max_tokens` entirely.** Both Mini arms default thinking on. A
request whose `max_tokens` is small can return **200 with empty or partial `content` and the whole
budget spent in `reasoning_content`**. That is a **client budget behavior, not a serve defect**:
raise `max_tokens`, or read the reasoning channel, rather than blaming the arm.

**Context is capped, not exercised.** Both Mini arms configure 131,072 of the 1M trained window.
Nothing has been measured near that boundary on any route, and the SGLang KV grant is the only
evidence that a longer window would fit.

**Third-party numbers stay third-party.** Single-GB10 SGLang figures of ≈66.5 tok/s (knapcio) and
≈59.3 tok/s (MiaAI TensorFold) are external calibration, not reproduced here; comparisons cross
harnesses, prompts and sampling.

## Not yet measured

- **Long context** — 131,072 is configured, not tested; no needle/haystack, no long-prefill probe.
- **Tool-call battery** — parsers are wired on both Mini arms (`inkling` / `inkling2` on SGLang,
  `--jinja` on llama.cpp); the PI-adapted llama.cpp arm scored 30/30 on tool-eval-bench's standard
  15-scenario suite (2026-12-02), while the SGLang arm has only the factory quality suite (12/12
  across contract, BFCL, hard, house and needle) and no full tool-eval-bench run.
- **Quality** — no gsm8k or arc pass; the PI adapter's Terminal-Bench delta is the author's number.
- **Vision** — the projector exists (0.639 GB `mmproj-F16.gguf`) but no arm wires it; no image
  request has been served, and the SGLang `--enable-multimodal` flag alone is not evidence.
- **DFlash2 SGLang beyond C10** — the arm has C1–C10 cells; no C16 cell is recorded.

## Attic index

- [`attic/inkling/ARMS-MANIFEST.md`](../../attic/inkling/ARMS-MANIFEST.md) — retirement record: operator directive, measured comparison and receipts, archived mod.
- [`zz-inkling-2-small-nvfp4-thinking-tools-tp4-vllm.yaml`](../../attic/inkling/zz-inkling-2-small-nvfp4-thinking-tools-tp4-vllm.yaml) — retired 2026-12-21 in batch `retire-abac56e6a401` (score 51.4, verdict failed): the authored Inkling 2 Small 594B TP4 probe, never booted.
- [`inkling-2-mini-nvfp4-dflash2-vllm.yaml`](../../attic/inkling/inkling-2-mini-nvfp4-dflash2-vllm.yaml) — retired 2026-12-16: authored stock-vLLM DFlash2 sibling, dominated on the 2026-12-13 harness.
- [`inkling-2-mini-nvfp4-dspark-sglang.yaml`](../../attic/inkling/inkling-2-mini-nvfp4-dspark-sglang.yaml) — retired 2026-12-16: vendor day-0 DSPARK SGLang route, superseded by the kept DFlash2 SGLang arm.
- [`inkling-2-mini-q4km-llamacpp.yaml`](../../attic/inkling/inkling-2-mini-q4km-llamacpp.yaml) — retired 2026-12-16: Q4_K_M llama.cpp route, superseded by the kept arms.
- [`inkling-2-mini-rightnow-dflash2-vllm.yaml`](../../attic/inkling/inkling-2-mini-rightnow-dflash2-vllm.yaml) — retired 2026-12-16: RightNow config wrapper with a prepared DFlash2 drafter on vLLM.
- [`mods/rightnow-drafter-prep/`](../../attic/inkling/mods/rightnow-drafter-prep/README.md) — archived lane-local drafter-prep mod (README.md, build_drafter.py, clamp_drafter_vocab.py, run.sh) for the retired RightNow arm.
- [`zz-declined-inkling-2-mini-exl3-3.03bpw-abliterated.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-exl3-3.03bpw-abliterated.yaml) — declined update tombstone for the EXL3 pack, not a runnable arm.
- [`zz-declined-hemma-inkling-2-mini-v0.5.yaml`](../../attic/inkling/zz-declined-hemma-inkling-2-mini-v0.5.yaml) — declined update tombstone for the Swedish GRPO derivative, not a runnable arm.
- [`zz-declined-inkling-2-mini-8q-rco-gptq.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-8q-rco-gptq.yaml) — declined update tombstone for the LexiSuite Q8_0 GGUF pack, not a runnable arm.
- [`zz-declined-inkling-2-mini-mlx.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-mlx.yaml) — declined update tombstone for the Apple MLX build, not a runnable arm.
- [`zz-declined-inkling-2-mini-lexisuite-aio-image.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-lexisuite-aio-image.yaml) — declined update tombstone for the LexiSuite USB OS image, not a model checkpoint and not a runnable arm.
- [`zz-declined-hemma-inkling-2-mini-v0.6.yaml`](../../attic/inkling/zz-declined-hemma-inkling-2-mini-v0.6.yaml) — declined update tombstone for the hemma RL checkpoint, not a runnable arm.
- [`zz-declined-inkling-2-mini-gguf.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-gguf.yaml) — declined update tombstone for the third-party Q4_K_XL GGUF pack, not a runnable arm.
- [`zz-declined-inkling-2-mini-hadrian-aether.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-hadrian-aether.yaml) — declined update tombstone for the Hadrian Aether `.aether` pack, not a runnable arm.
- [`zz-declined-shardiolabs-inkling-2-mini-nvfp4-fp8.yaml`](../../attic/inkling/zz-declined-shardiolabs-inkling-2-mini-nvfp4-fp8.yaml) — declined update tombstone for the shardiolabs NVFP4+FP8 checkpoint, not a runnable arm.
- [`zz-declined-inkling-2-mini-nvfp4-mxfp8-loom.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-nvfp4-mxfp8-loom.yaml) — declined update tombstone for the AMD Loom-format 1bit-MONSTER pack, not a runnable arm.
- [`zz-declined-inkling-2-mini-llama-prune-38-text.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-llama-prune-38-text.yaml) — declined update tombstone for the 80/128-expert REAP-pruned text-only `mkurman` checkpoint, not a runnable arm.
- [`zz-declined-kindlingai-inkling-2-mini-exlr8.yaml`](../../attic/inkling/zz-declined-kindlingai-inkling-2-mini-exlr8.yaml) — declined update tombstone for the kindlingai `exlr8`/EXL3 trellis pack, not a runnable arm.
- [`zz-declined-inkling-2-mini-elvez-nvfp4-gguf.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-elvez-nvfp4-gguf.yaml) — declined update tombstone for the gated ELVEZ NVFP4 GGUF pack, not a runnable arm.
- [`zz-declined-hemma-inkling-2-mini-v0.7.yaml`](../../attic/inkling/zz-declined-hemma-inkling-2-mini-v0.7.yaml) — declined update tombstone for the hemma v0.7 RL checkpoint, not a runnable arm.
- [`zz-declined-palimpsest-inkling-2-mini-nvfp4.yaml`](../../attic/inkling/zz-declined-palimpsest-inkling-2-mini-nvfp4.yaml) — declined update tombstone for the palimpsest refusal-ablated derivative, not a runnable arm.
- [`zz-declined-inkling-2-mini-infernix.yaml`](../../attic/inkling/zz-declined-inkling-2-mini-infernix.yaml) — declined update tombstone for the Infernix-engine-only `.infernix` pack, not a runnable arm.

[thinkingmachines/Inkling-2-Mini]: https://huggingface.co/thinkingmachines/Inkling-2-Mini
[thinkingmachines/Inkling-2-Small]: https://huggingface.co/thinkingmachines/Inkling-2-Small
[harness-hub/Inkling-2-Mini-pi-adapted]: https://huggingface.co/harness-hub/Inkling-2-Mini-pi-adapted
