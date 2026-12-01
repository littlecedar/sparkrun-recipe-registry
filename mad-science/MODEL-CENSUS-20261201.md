# Model checkpoint census — 2026-12-01

One pass over eight operator-supplied checkpoints: shape, weight bytes, license, engine support today, lane,
node fit, and verdict. No recipe boots this turn; every row is a paper decision, and the seven armable ones
carry a queue row.

## Method

- **Shape and bytes** — HF API `/api/models/<id>?blobs=true` (sha, `safetensors.total`, dtype map) and
  `/tree/main?recursive=true`, summing every file's blob `size`. Byte figures are decimal, GiB in parentheses.
  **VERIFIED** means read from the API, config, card, or source.
- **Engine today** — the vLLM `docs/models/supported_models.md` roster on `main`, GitHub code search over
  `sgl-project/sglang` and `ggml-org/llama.cpp`, and the shipped image pins in this repo.
- **Node fit** — one node carries 128 GB unified; a quartet leaves about 440–470 GiB usable for weights plus KV.

## Summary

| # | Candidate | Shape | Bytes | License | Engine today | Lane | Nodes | Verdict |
|---|-----------|-------|-------|---------|--------------|------|-------|---------|
| 1 | `Aleph-Alpha/Kolibri-1.1` | 75.1B / 3.44B active, 50 layers, 384 experts top-6 | 77,556,017,718 (72.23 GiB) FP8 | apache-2.0 | plugin v2 needs vLLM 0.33; llama.cpp PR open | explore | 1 (2 for 262k+) | needs a build |
| 2 | `mistralai/Mistral-Multimodal-Embed-1B` | 1.24B dual encoder, 1,024-dim | 2,500,481,719 (2.33 GiB) BF16 | apache-2.0 | transformers only (custom code) | embed | 1 | needs a build |
| 3 | `harness-hub/Inkling-2-Mini-pi-adapted` | LoRA 53.5 MB on a 26.4B / 3.4B active base | 116,065,714 (0.11 GiB) | apache-2.0 | vLLM `Inkling2Loop`; GGUF exists | inkling | 1 | arm now |
| 4 | `tencent/Hy-MT3-30B-A3B` | 30.1B / 3B active, 48 layers, 128 experts top-8 | 60,144,285,893 (56.01 GiB) BF16 | apache-2.0 | vLLM `HYV3`; llama.cpp `hy_v3` | mt (new) | 1 | arm now |
| 5 | `inclusionAI/LingSante-3.1-flash-MXFP4` | 560B / 25B active, 72 layers, 512 experts top-8 | 313,231,877,012 (291.72 GiB) MXFP4/FP8 | MIT | SGLang main + Humming; no image | ling (new) | 4 | needs a build |
| 6 | `inclusionAI/Skill-Venus-Embedding-0.6B` | 0.6B, 1,024-dim | 2,394,589,855 (2.23 GiB) F32 | apache-2.0 | qwen3 pooling already shipped | embed | 1 | arm now |
| 7 | `inclusionAI/Ling-3.2-air` | 124B / 5.5B active hybrid-linear MoE VL | 129,299,950,046 (120.42 GiB) FP8 | MIT | SGLang day-0 image, arm64 | ling (new) | 4 | arm now |
| 8 | `ai-sage/GigaChat3.5-Omni-432B-A28B` | 432B / 28B active, 40 layers, 256 experts top-8 | 436,987,523,943 (406.98 GiB) FP8 | MIT | SGLang PR #51276 open; vLLM none | media | 4 | no-fit |

## 1. Kolibri-1.1 — new model, not a revision of Kolibri-1

- **New checkpoint, new architecture string**: repo id `Aleph-Alpha/Kolibri-1.1` at sha `bfc33150d363`,
  `model_type: kolibri1_1`, `Kolibri1_1ForCausalLM`; 50 layers (2 dense + 48 MoE), 384 routed experts top-6 plus
  one shared, hidden 2,560, vocab 128,000, 262,144 native context (card: up to 1,048,576). The card states it
  continues from a Kolibri-1 mid-training checkpoint and adds 4:1 sliding-window-to-sparse attention. **VERIFIED.**
- **Weights**: 75,112,665,344 params; 72,721,367,040 FP8_E4M3 plus 2,391,298,304 BF16; 31 shards totalling
  77,556,017,718 B. FP8 block 128×128 with gates and `lm_head` unconverted. **VERIFIED** (API + config).
- **Engine**: vLLM `main` registers `Kolibri1ForCausalLM` only, not `kolibri1_1`. The vendor plugin v2.0.0
  (`pyproject`: `vllm>=0.33.0,<0.34.0`, sparse-attention kernels) postdates the resident vLLM 0.32.0rc1, and the
  vendor GHCR image is recorded in `attic/explore/kolibri-1-78b-fp8-vllm.yaml` as amd64-only, so GB10 needs a
  stock arm64 vLLM 0.33 image plus the plugin. llama.cpp PR #32891 (`kolibri1_1`) is **open** at head `5f4d2228`,
  so the shipped `b80ec40` llama.cpp image cannot load the GGUFs either. **VERIFIED** (vLLM doc, GitHub API).
- **Quantizations**: FP8 original; GGUF Q3_K_M 35.98 GB, Q4_K_M 45.51 GB, Q8_0 80.0 GB, plus 1.75–2.25 bpw
  packs in `Aleph-Alpha/Kolibri-1.1-GGUF`. **VERIFIED** (tree sizes).
- **Overlap**: existing arms serve Kolibri-1, not 1.1 — `recipes/explore/kolibri-1-apex-24bpw-llamacpp.yaml` and
  the `attic/explore/` vLLM/GGUF set, pinned at `258cae8f`. That repo's head is now `59859a13` (2026-11-23), a
  drift in the retired arms only.
- **Fit**: 72.2 GiB of weights on a 128 GB node leaves roughly 45 GiB for KV, enough for the native 262,144
  window at low concurrency; 2 nodes for long context at higher concurrency. Lane **explore** (Kolibri's home).
- **Verdict: needs a build** — vLLM 0.33 arm64 image plus `aleph-alpha-inference` v2, or llama.cpp at PR #32891.
  Queue `explore-kolibri-1.1-fp8`.

## 2. Mistral-Multimodal-Embed-1B — custom-code dual encoder

- 1,241,620,225 params (vision tower 409M, spatio-temporal encoder 50M, text tower 783M); one 2.48 GB
  safetensors; repo 2,500,481,719 B. 1,024-dimensional shared space, no fixed text limit (131k-entry tokenizer).
  Apache-2.0, ungated. **VERIFIED** (API, config, card).
- **Engine**: model type `mistral_contrastive`, custom `modeling_*.py`; no vLLM, SGLang, or TEI path. The card
  tests transformers 4.57–5.23. **VERIFIED** (vLLM roster, code search).
- **Fit and lane**: 2.33 GiB on one node; lane **embed**, as a `*-transformers-script` arm with
  `readiness.inference: false` (the lane's pooling recipes already set that).
- **Verdict: needs a build** — a transformers script arm; no image work. Queue `embed-mistral-multimodal-embed-1b`.

## 3. Inkling-2-Mini-pi-adapted — LoRA on a served base

- A PEFT LoRA for `thinkingmachines/Inkling-2-Mini`: `adapter_model.safetensors` 53,507,400 B plus an identical
  `vllm/adapter_model.safetensors`; repo 116,065,714 B of weights and card media. Apache-2.0. **VERIFIED.**
- **Engine**: vLLM lists `Inkling2LoopForConditionalGeneration` (base 26,388,646,440 params); the lane's SGLang
  arm boots the vendor `inkling-2-mini` image. Serving route is vLLM LoRA (`--enable-lora`) or llama.cpp with
  `harness-hub/Inkling-2-Mini-pi-adapted-GGUF` (Q8_0 27.82 GB plus a 26.75 MB F16 LoRA). **VERIFIED** (vLLM
  roster, GGUF tree).
- **Drift**: the lane's arms pin base `c9d02830`; the base repo head moved to `fcd43a42` on 2026-11-30 22:50
  UTC. The adapter card does not name a base revision. **VERIFIED** (API `lastModified`).
- **Fit and lane**: one node; lane **inkling**, TP1 like both existing arms.
- **Verdict: arm now** (author the LoRA variant, then one 7-turn tool-calling trial). Queue `inkling-2-mini-pi-lora`.

## 4. Hy-MT3-30B-A3B — translation, both engines carry the architecture

- 30,064,725,888 params, 48 layers, hidden 2,048, 128 experts top-8, vocab 120,832, `max_position_embeddings`
  262,144; the card's generation guidance recommends `max_context: 8192` per translation call. Repo
  60,144,285,893 B BF16; GGUF IQ2 13.08 GB, Q4_K_M 19.50 GB, Q8_0 32.79 GB. Apache-2.0. **VERIFIED** (config,
  tree, card).
- **Engine**: `HYV3ForCausalLM` is on the vLLM supported roster (`tencent/Hy3` family); llama.cpp has
  `src/models/hy-v3.cpp`, present in the shipped `upstream-b80ec40` image (2026-11-29). Card also lists an FP8
  variant. **VERIFIED.**
- **Fit and lane**: 56.01 GiB BF16 or 19.50 GB at Q4_K_M on one node. No translation lane exists; the four
  current lanes are capability lanes, so **propose lane `mt`** (name `mt`, one arm to start).
- **Verdict: arm now** — start with the Q4_K_M GGUF on the resident llama.cpp image, one node. Queue
  `mt-hy-mt3-30b-a3b`.

## 5. LingSante-3.1-flash-MXFP4 — 560B at 291.72 GiB, engine not published

- Config reports 294,289,983,808 stored params: 277,830,696,960 I8 values that unpack two MXFP4 weights each,
  so the card's ~560B total / ~25B active is right. 72 layers, hidden 4,096, 512 experts top-8, 262,144 context,
  KDA linear attention plus MLA. Repo 313,231,877,012 B. MIT, ungated. **VERIFIED** (config, card, tree).
- **Engine**: the card's launch line needs SGLang with the `humming` MoE runner and Humming 0.1.12. SGLang `main`
  carries `configs/bailing_hybrid.py` and `layers/moe/moe_runner/humming.py`, but no published image names that
  build, and vLLM registers `bailing_hybrid` only in speculative/arch-conversion paths. **VERIFIED** (code search).
- **Fit**: 291.72 GiB across TP4/EP4 is 72.9 GiB per node, leaving about 37 GiB per node (roughly 150 GiB total)
  for KV at 262,144 context. Fits; 4 nodes as the card recommends.
- **Lane**: the Ling family has no lane; Ling-3.0-flash was retired to `attic/explore`. **Propose lane `ling`**
  for candidates 5 and 7.
- **Verdict: needs a build** — an SGLang-main image carrying Humming, then a TP4 boot. Queue
  `ling-lingsante-3.1-flash-mxfp4`.

## 6. Skill-Venus-Embedding-0.6B — a drop-in pooling model

- 595,776,512 params, F32 weights (2.38 GB), 1,024-dimensional output, fine-tuned from
  `Qwen/Qwen3-Embedding-0.6B`; repo 2,394,589,855 B. Apache-2.0. **VERIFIED** (API, card).
- **Engine and lane**: the `qwen3` pooling architecture is already served by
  `recipes/embed/qwen3-embedding-0.6b-vllm-b12x.yaml`; this is a repo-id swap plus the lane's `readiness.inference:
  false` handling. One node, lane **embed**.
- **Verdict: arm now**. Queue `embed-skill-venus-0.6b`.

## 7. Ling-3.2-air — 124B/5.5B active, day-0 image exists

- Hybrid-linear MoE VL: 124B total / 5.5B active, 2 dense layers, 262,144 context, `bailing_moe_v3_vl`,
  `BailingMoeV3VLForConditionalGeneration`. Repo 129,299,950,046 B FP8 (126,609,211,392 E4M3). MIT. **VERIFIED.**
- **Engine**: the card's day-0 image `lmsysorg/sglang:dev-Ling-3.0-flash-VL` exists and publishes an arm64
  manifest, with a TP4 launch, NEXTN MTP, and `ling3` parsers; vLLM `main` also lists the architecture.
  **VERIFIED** (Docker Hub manifest, vLLM roster).
- **Fit**: 120.42 GiB across TP4 is 30.1 GiB per node, leaving roughly 80 GiB per node for KV — comfortable; the
  card's own recipe is TP4. TP2 is plausible (60.2 GiB per node, roughly 50 GiB left) but unproven on GB10.
- **Lane**: **ling** (proposed), the same family as candidate 5.
- **Verdict: arm now** — clone the card's TP4 recipe onto the day-0 image. Queue `ling-3.2-air-tp4`.

## 8. GigaChat3.5-Omni-432B-A28B — no fit on a quartet

- 433,568,418,560 params (430,280,736,768 FP8_E4M3 plus BF16 encoders), 40 layers, hidden 7,168, 256 experts
  top-8, MLA plus GatedDeltaNet, three MTP heads, 131,072 context. InternViT 300M vision encoder plus a GigaAM
  audio encoder. Repo 436,987,523,943 B. MIT. **VERIFIED** (config, card, tree).
- **Engine**: support rides on SGLang PR #51276, still **open** at head `73fe0577`; vLLM has no `gigachat3_5_omni`
  architecture. The card's reference launch is TP8 on eight H100s. **VERIFIED** (GitHub API, vLLM roster).
- **Fit arithmetic**: 406.98 GiB of weights over TP4 is 101.7 GiB per node against roughly 110–118 GiB usable,
  leaving 8–16 GiB per node; the quartet's 440–470 GiB total leaves 33–63 GiB for KV, activations, and the
  encoders at 131,072 context. **No-fit** on the quartet; it would need eight nodes.
- **Lane and verdict**: media (its omni audio/video surface matches the media script arms), but **no-fit** today,
  and it needs an engine. No queue row.

## Lane calls and new lanes

| Call | Candidate | Reason |
|------|-----------|--------|
| explore | Kolibri-1.1 | Kolibri's tracked home; the GGUF arm still lives in `recipes/explore/` |
| embed | Mistral-Multimodal-Embed-1B, Skill-Venus | the lane already serves pooling models and sets `readiness.inference: false` |
| inkling | Inkling-2-Mini-pi-adapted | same base and engines as both shipped arms |
| ling (new) | LingSante, Ling-3.2-air | two Ling checkpoints now; the retired Ling-3.0-flash arms sit in `attic/explore` |
| mt (new) | Hy-MT3-30B-A3B | translation is a capability no current lane covers |
| media | GigaChat Omni (no-fit) | omni audio/video script arms live in media |

## Not verified

- sm121 behavior of the Kolibri vendor plugin, of SGLang main (LingSante), and of the GigaChat PR branch.
- Whether the pi-adapted LoRA binds the exact base revision the lane pins (`c9d02830`); the card is silent.
- Whether llama.cpp applies the pi-adapted LoRA GGUF to the Q8_0 GGUF; the arch exists, the pair is untested.
- Throughput of any row — this census ran no boots.
