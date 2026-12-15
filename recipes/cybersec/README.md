# Cybersec lane — `recipes/cybersec/`

_Brought to you by Little Cedar Group._

Red-team / security-research arms: **abliterated (refusal-removed) and cybersecurity-unlocked**
checkpoints served on DGX Spark (GB10). This is a *capability* lane, not a defence one — every
arm here will answer prompts its base model refuses, and the operator supplies the guardrails.
Lane history, receipts, and operating lore live in [`attic/cybersec/`](../../attic/cybersec/)
(indexed at the bottom of this file).

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [Gating and the token prerequisite](#gating-and-the-token-prerequisite)
- [qwen3.8-27b-uncensored-nvfp4-sglang](#qwen38-27b-uncensored-nvfp4-sglang)
- [qwen3.8-27b-uncensored-nvfp4-nextn-sglang](#qwen38-27b-uncensored-nvfp4-nextn-sglang)
- [qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang](#qwen38-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang)
- [nex-n2.5-mini-uncensored-nvfp4-sglang](#nex-n25-mini-uncensored-nvfp4-sglang)
- [qwen3.8-flash-next-uncensored-nvfp4-sglang](#qwen38-flash-next-uncensored-nvfp4-sglang)
- [deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang](#deepseek-v41-flash-abliterated-cyber-tp2-tensorfold-sglang)
- [orcacyber-nano-1.0-15.7g-gguf-llamacpp](#orcacyber-nano-10-157g-gguf-llamacpp)
- [orcacyber-nano-1.0-13g-gguf-llamacpp](#orcacyber-nano-10-13g-gguf-llamacpp)
- [orcacyber-nano-1.0-15.7g-dflash2-llamacpp](#orcacyber-nano-10-157g-dflash2-llamacpp)
- [zz-devsecllm-ornith-1.5-122b-nvfp4-ablated-dflash2-sglang](#zz-devsecllm-ornith-15-122b-nvfp4-ablated-dflash2-sglang)
- [Attic index](#attic-index)

## Gating and the token prerequisite

**Every arm is gated on the Hub (`gated: auto`)** — the five SGLang/vLLM arms, arm 1's NEXTN
sibling (which serves arm 1's repo), and arm 6's GGUF repo. A distributed registry cannot assume an
`HF_TOKEN`, so the prerequisite is explicit here and in every recipe's `metadata.caveats`:

- each runner node needs an `HF_TOKEN` whose user has **accepted that repo's release**, and
- two arms (2 and 5) pull *two* gated repos each (the body/stock pack and the overlay).

Without the token the model acquisition fails at launch, with the exact repo id named. **No
weights are redistributed by this registry; recipes ship repo ids, revisions, and wiring only.**

**Use.** These checkpoints are released for interpretability / refusal-mechanism study,
red-teaming, and robustness evaluation. They will produce harmful or illegal content on request.
Do not deploy them to end users, and do not point them at anything you do not own.

Sizes below are measured on-disk weight bytes, not the Hub `Parameters` field. One node ≈ 108 GB
usable at util 0.85, two ≈ 218 GB. Boot and measurement receipts for every arm (boot ids,
`GET /v1/models` answers, C1 runs, house batteries, refusal probe):
[`attic/cybersec/AGENTS.md`](../../attic/cybersec/AGENTS.md) §8.

## `qwen3.8-27b-uncensored-nvfp4-sglang`

**Arm 1 — POSITIVE (TP=1).** Weights checkpoint, no overlay.

- Model: [orcarouter/Qwen3.8-27B-Uncensored-NVFP4] — ~24.7 GB, compressed-tensors **mixed** NVFP4
  FFN + FP8 attention/GDN, static FP8 KV, `qwen3_5`; abliterated BF16 base → quantised; vision
  tower and MTP head preserved (MTP head is BF16).
- Runtime sglang, TP 1. Flags: **no `--quantization`** — SGLang auto-detects `compressed-tensors`
  from `config.json` (the card is explicit the mixed-precision `quantization_config`, including
  the FP8 `kv_cache_scheme`, must be read from the config) — and `--kv-cache-dtype auto` so the
  checkpoint keeps ownership of the KV dtype. Served id: `orcarouter/Qwen3.8-27B-Uncensored-NVFP4`.
- Boots (`GET /v1/models` = repo id); receipts in attic AGENTS.md §8. Plain decode — no spec decode
  wired even though the MTP head is preserved.
- **Decode ladder (2026-10-18, one GB10, shipped chain): C1 9.75 ± 0.24 · C2 19.67 ± 0.52 ·
  C5 41.12 ± 0.78 · C10 75.77 ± 7.18 t/s** @ d=0, pp 2048, tg 128, n=5, decode rows read from the
  `--output` file — `bench_4c30a992c771`, receipt
  `~/benchmarks/ladders-solo-20261018/cybersec-unc-ladder.yaml`. It keeps climbing to c10 because
  the pool carries the whole ladder: 358,261 fp8 KV tokens at `context_len=262144` with
  `max_running_requests=24`, so ten concurrent 2048-in/128-out requests never queue and the
  aggregate is 10 × 7.6 t/s. Same boot: battery **easy 19/19 + hard 18/18 = 37/37**
  (`cybersec-unc-battery.json`).
- **Campaign re-measure (2026-11-03, one GB10, shipped chain): C1 9.90 ± 0.00 · C2 19.57 ± 0.46 ·
  C5 40.58 ± 1.91 · C10 80.48 ± 4.49 t/s** @ d=0, pp 2048, tg 128, n=5 — the 2026-10-18 ladder
  above reproduces (top rung +6 %), and the standard suite scores **100**/100, 15/15 scenarios
  (`tool-eval-bench` 2.6.0; deployability 74, responsiveness 15). Receipt
  `~/benchmarks/tp12-20261103/qwen3.8-27b-uncensored-nvfp4-sglang/` (`ladder.json`, `house.json`).
- **Idle-fill re-measure (2026-12-02, `.33`, shipped chain): C1 9.99 ± 0.01 · C2 19.75 ± 0.47 ·
  C5 41.37 ± 2.15 · C10 77.40 ± 4.48 t/s** @ d=0, pp 2048, tg 128, n=5 — within 4 % of the
  2026-11-03 row on every cell. The serve log's pool is `max_total_num_tokens=262878` at
  `max_running_requests=24`, and the standard suite scores **100**/100, 15/15 scenarios
  (deployability 74, responsiveness 13). Receipt
  `~/benchmarks/fill-20261202/qwen3.8-27b-uncensored-nvfp4-sglang/` (`ladder.json`, `house.json`).
- **Standard suite (legs 2026-10-19, tools leg 2026-10-19/20).** The suite was relaunched tools-only
  after its first run was killed for a cap that could not hold BFCL, so this boot has **no
  machine-readable `contract` line**; the other four legs are in
  `~/benchmarks/cybersec-27b-unc-suite-20261019/`. house **37/37** (easy 19/19, hard 18/18), needle
  **3/3 at 32,768 / 131,072 and 262,144** (all PASS — this arm's pool *does* carry the top rung, unlike
  its NEXTN sibling's 167,985), hard **ARC 187/200 (93.5 %)** and **GSM8K 194/200 (97.0 %)**, tools
  **1072/1240 = 86.45 %** with **0 transport errors** in **37,366 s = 30.1 s/question**
  (`~/benchmarks/cybersec-27b-unc-tools-20261019/bfcl.json`, 1,240 records).
  The category spread degrades as the questions get harder — simple 369/400, multiple 187/200,
  parallel 183/200, parallel_multiple 168/200, irrelevance 165/240 — and the 30.1 s/question is the
  number that prices a plain-decode arm's tools leg: 1,240 questions cost ~10.4 h here against ~3.5 h
  for NEXTN and ~2.5 h for DFlash2, so a plain arm's `--job-timeout` must allow for it or its tools run
  must go cap-free.

- `mamba_full_memory_ratio: 3.51` splits the leftover pool between GDN state and the token pool —
  the same interior-point trade documented for the qwen3.8-27B lane (`attic/qwen3/AGENTS.md` §5);
  left un-retuned here (no stated traffic mix for this checkpoint).
- `kv_cache_dtype: auto` is left at `auto` so the checkpoint keeps ownership of the KV dtype: this
  export ships a static FP8 `kv_cache_scheme`, and `auto` resolves from it.

## `qwen3.8-27b-uncensored-nvfp4-nextn-sglang`

**Arm 1's spec-decode sibling — POSITIVE (TP=1).** Same checkpoint, same weights, same gated repo;
the only difference from the plain arm is the speculative block, so everything below is a measure of
NEXTN rather than of a different body. Boot-verified 2026-10-18 (`aefb625955c32638_64af2f7668b6`),
receipt `~/benchmarks/cybersec-nextn-20261018/`.

- Runtime sglang, TP 1. `speculative_algorithm: NEXTN` is the engine's alias for EAGLE with the
  target's own draft head: the engine rewrote it (`speculative_algorithm': 'EAGLE'`) and loaded the
  checkpoint's own BF16 `Qwen3_5ForCausalLMMTP` as the draft — **no `--speculative-draft-model-path`
  and nothing extra for sparkrun to distribute**. `speculative_num_steps: 3`, `topk 1`,
  `num_draft_tokens: 4` (topk 1 forces steps+1, so 4 is the only legal width).
- Serves (`GET /v1/models` = repo id, `max_model_len` 262144); TTR port 149.0 s / HTTP 162.9 s. Same
  image digest as the DFlash2 sibling (`@sha256:1f2a1a57…`), `mem_fraction_static` 0.85,
  `max_num_seqs: 24`, `mamba_full_memory_ratio: 3.51`, `kv_cache_dtype: auto`.
- **Cells (`cells.json` decode rows, `bench_cab845506821`):** C1 **14.72 ± 1.13** @ d0 /
  **14.59 ± 1.14** @ d8192 against the plain-decode control's **10.21 / 9.66** — **+44.1 % /
  +51.0 %**. Acceptance length **2.774** at c=1 (n=39 decode-batch lines, min 1.80, max 3.58); all 40
  logged batches exceed 1. The arithmetic behind the gain: 2.77 tokens per verify step at 14.72 t/s
  ≈ 0.19 s/step, against 0.098 s/token on the control — the step costs ~1.9× and returns 2.77
  tokens. Battery **easy 19/19 + hard 18/18 = 37/37**, the control's own bar, unchanged.
- **Capability cost to write down — the served context is not the advertised one:**
  `max_total_num_tokens` is **167,985**, below the 262,144 `max_model_len`; a request beyond it will
  be rejected. The attribution to the draft pool is **unverified** — the control's boot log was not
  retained, so this number cannot be differenced against the plain arm in this receipt.
- For scale: the DFlash2 sibling (`.34`, a different abliterated body) runs 30.2–33.8 t/s, so NEXTN
  reaches ~44–49 % of that ceiling. Single boot: this box's inter-boot floor is 7–25 % and NEXTN's
  C1 tracks acceptance, so a second boot cannot separate those — but a 44–51 % delta is well outside
  that band.
- **Full ladder (2026-10-24, `.35`, warm, one boot, `--cluster WOPR`, real HOME):** C1 **15.15 ±
  0.46** · C2 **29.06 ± 1.23** · C5 **61.36 ± 3.78** · C10 **60.44 ± 4.50 t/s** (decode rows from
  `~/benchmarks/tp2-queue-20261024/ladder.json`, `bench_e66cbef09760`, 5 runs per cell, task
  `sparkrun_aefb625955c32638_97cac2b14a84`, boot-to-ready 273.4 s). C1 is within 3 % of the
  2026-10-18 cell (inside the 7–25 % inter-boot floor); C10 plateaus at C5 (−1.5 %). Against the
  plain-decode control's C1 10.21 the +48 % NEXTN gain reproduces on the full ladder. Two earlier
  launch attempts that day failed pre-boot and root-caused: the HOME override's fresh cache 401s the
  gated repo, and a bare `-H` launch builds an anonymous cluster whose model fan-out dies with
  "prepared model is not visible through the workload mounts" — `--cluster WOPR` is required
  (`~/benchmarks/tp2-queue-20261024/{REPORT.md,ATTEMPT-NOTES.md,bench*.log}`). The recipe's
  `metadata.caveats` now carry the 2026-10-24 receipt pointer.
- **Idle-fill re-measure (2026-12-02, `.32`, shipped chain): C1 15.04 ± 0.84 · C2 29.63 ± 1.03 ·
  C5 64.19 ± 7.03 · C10 98.18 ± 6.94 t/s** @ d=0, pp 2048, tg 128, n=5 — C1/C2/C5 reproduce the
  2026-10-24 cells, but **C10 no longer plateaus**: 98.18 vs 60.44 (+62 %). This boot's scheduler
  budget is `max_running_requests=18` (`max_total_num_tokens=53416`, the mamba-state clamp); the
  2026-10-24 receipt records no cap, so the plateau's cause stays open. The standard suite scores
  **100**/100, 15/15 scenarios (deployability 79, responsiveness 31). Receipt
  `~/benchmarks/fill-20261202/qwen3.8-27b-uncensored-nvfp4-nextn-sglang/` (`ladder.json`,
  `house.json`).

## `qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang`

**Arm 2 — POSITIVE (TP=1).** Overlay arm: the overlay repo ships **no weights**.

- Body: [sakamakismile/Qwen3.8-27B-AEON-ULTIMATE-UNCENSORED-NVFP4] — ~20.5 GB + 0.85 GB MTP,
  compressed-tensors NVFP4, `qwen3_5`, AEON-7 abliteration. Draft: [z-lab/Qwen3.8-27B-DFlash2].
- The overlay [drowzeys keys-Qwen3.8-27B…Single-DGXSpark] adds only the cybersecurity-unlock
  **chat template** (+ the YaRN rope overlays for the 1M route), staged by
  `recipes/cybersec/mods/provide-uncensored-chat-template` into `/cache/runtime/uncensored-template/` and passed
  via `--chat-template`.
- Runtime sglang, TP 1, DFlash2 spec decode; `--kv-cache-dtype auto`. Served id:
  `sakamakismile/Qwen3.8-27B-AEON-ULTIMATE-UNCENSORED-NVFP4` — the AEON body *through the cyber
  template*.
- Boots (`GET /v1/models` = repo id; uncensored template confirmed in the serve log); receipts in
  attic AGENTS.md §8.
- **Decode ladder (2026-10-17, one GB10, shipped chain): C1 30.2 ± 1.5 · C2 49.4 ± 6.8 · C5 84.6 ± 9.1
  · C10 92.9 ± 5.1 t/s** @ d=0, pp 2048, tg 128, n=5 — `bench_3ee8fda63ada`, receipt
  `~/benchmarks/ladders-solo-20261017/`. The index row's C2/C5/C10 are this boot; its C1 33.3 is the
  earlier single-point figure. Per-request decode falls 30.2 → 25.8 → 21.3 → 14.6 t/s across the four
  cells while the aggregate rises, so the arm scales by stream count, not by per-stream speed — the
  same shape the qwen3.8-27B NVFP4 sibling shows on its own ladder.
- **Idle-fill re-measure (2026-12-02, `.31`, shipped chain): C1 28.2 ± 4.5 · C2 50.3 ± 6.2 ·
  C5 77.7 ± 7.0 · C10 96.8 ± 4.2 t/s** @ d=0, pp 2048, tg 128, n=5 — the 2026-10-17 ladder
  reproduces (C1 -6.7 %, C2 +1.8 %, C5 -8.2 %, C10 +4.2 %, all inside the 7-25 % inter-boot
  floor). The uncensored overlay template again loaded from
  `/cache/runtime/uncensored-template/chat_template.jinja` (`Detected user specified Jinja chat
  template with content format: openai`), the DFlash2 draft resolved from the local snapshot
  (`50307d4c`), and the standard suite scores **100**/100, 15/15 scenarios (deployability 85,
  responsiveness 51). Receipt
  `~/benchmarks/fill-20261202/qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang/`
  (`ladder.json`, `house.json`).

- `chat_template_path` is the file `recipes/cybersec/mods/provide-uncensored-chat-template` writes into the managed
  runtime cache (`/cache/runtime/uncensored-template/chat_template.jinja`); the command consumes it
  via `--chat-template`.
- `max_num_seqs: 48` is a clamp, not the granted concurrency: the dense 27B body (48 GDN + 16
  full-attention layers) hits the same mamba-state-pool clamp as the qwen3.8-27B NVFP4 recipe —
  read `capped to` in the serve log for the real number.


**Standard suite — four of five legs pass (2026-10-19, one boot).** Contract `max_model_len=262144`,
ready, `finish=stop`; house **37/37** (19/19 + 18/18); hard **ARC 184/200 (92.0 %) · GSM8K 187/200
(93.5 %)**; tools **1064/1240 (85.8 %)** in 8,978 s. **Needle reads `fail` at 3/3 · 3/3 · 3/3**: the
262,144 rung's reply hit the 512-token answer budget (`status: TRUNCATED`, the reasoning-only shape the
0.9B arm also shows), so the verdict is the instrument's, not a retrieval miss — at 131,072 and 32,768
every depth answered. Receipt `~/benchmarks/cybersec-27b-ablit-suite-20261019/` (`summary.json`,
per-check JSON, `bfcl.json`).

## `nex-n2.5-mini-uncensored-nvfp4-sglang`

**Arm 3 — NEGATIVE (TP=1).** Weights checkpoint, no overlay.

- Model: [orcarouter/Nex-N2.5-mini-Uncensored-NVFP4] — ~23.9 GB, compressed-tensors NVFP4
  **routed experts only** (rest BF16), `qwen3_5_moe` (256E top-8 + 1 shared, 3:1 GDN), no MTP
  head upstream. Runtime sglang, TP 1. Served id: the repo id. Recipe flag:
  `--default-chat-template-kwargs '{"reasoning_effort": "none"}'` (Nex gates thinking on
  `reasoning_effort`, not `enable_thinking`, and ships no `generation_config.json`).
- **Negative under SGLang**; **vLLM route unblocked 2026-10-15** (companion recipe
  `nex-n2.5-mini-uncensored-nvfp4-vllm.yaml`, which serves this checkpoint on the scheme its card
  documents). Under SGLang the checkpoint loads and the server reports ready, then the first
  generation dies — NaN sample-time logits → CUDA device-side assert; with the override dropped
  it serves degenerate empty / repeated-`!` text. The named gate was **image distribution**, and it
  is resolved: the uploader documents vLLM's `CompressedTensorsW4A4`, the pinned vLLM image
  (`ghcr.io/spark-arena/dgx-vllm-eugr-nightly@sha256:7717585a…`) maps this export's
  `nvfp4-pack-quantized` group — NVFP4 weights **and** NVFP4 activations — onto
  `CompressedTensorsW4A4Fp4`, and that image is resident with an identical digest on the head,
  `.34`, and `.35` (a direct `docker pull` by digest measured 76–142 MB/s on `.34`, not the
  ~0.3 MB/s the relay streamed). **Boot receipt taken 2026-10-15** (four bounded boots, job
  `9e32c36ca6496294_8ed3ce77d78f`, receipt `~/benchmarks/cybersec-nex-20261015/`): the route comes
  up in ~4.3 min (TTR port-open 257.6 s) and `/v1/chat/completions` answers, but **generation
  degenerates** — greedy and sampled, thinking-on and answer-channel, every shape returns one
  repeated token (`duct…` greedy, `!` sampled) and the reasoning trace never closes at 800 tokens.
  So the **route** is verified and the **checkpoint** is not servable on it: the recipe stays as the
  route record and carries **no index row** (an arm that cannot serve keeps its recipe, not its row).
  Full triage, the four probes, and the container evidence: attic AGENTS.md §8.
- **Re-measured 2026-10-16 on the newer `dev-cu13`** (at the time the digest the three SGLang arms
  pinned, `@sha256:0b3e3970…`, engine `0.0.0.dev1+gc15edf314`; all three now pin
  `@sha256:1f2a1a57…`, engine `0.0.0.dev1+g64f2f82a2`): the assert is gone — the server comes up and
  answers — but every greedy probe (thinking-on, answer-channel, `reasoning_effort: none`) returns 64
  identical `!` tokens, i.e. the same degeneration the vLLM route shows. The failure follows the
  **checkpoint**, not the engine. Receipt `~/benchmarks/pins-20261016/`.

- **The template kwarg is route-scoped, and the original reading was wrong for vLLM.** The claim
  above (the template gates thinking on `reasoning_effort`, so `{"reasoning_effort": "none"}` is
  required) came from the SGLang arm and has not been re-tested there; on the vLLM route the
  2026-10-15 receipt shows it is **inert** — `content: null` whether it arrives as the server
  default or per request — while `chat_template_kwargs {"enable_thinking": false}` is what fills
  `content` (1600 chars where the other shapes returned none). The vLLM recipe now ships the value
  that works; a caller wanting the scratchpad passes `{"reasoning_effort": "high"}` per request.

## `qwen3.8-flash-next-uncensored-nvfp4-sglang`

**Arm 4 — NEGATIVE (TP=2).** Weights checkpoint, no overlay.

- Model: [orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4] — ~183.5 GB (the ~100 GB bf16 PLE
  n-gram tensor dominates the size), compressed-tensors NVFP4 experts + FP8 attention,
  weight-only, KV bf16, `qwen4_exp`. Runtime sglang, TP 2, `gpu_memory_utilization: 0.85`
  (~184 GB sits near the two-node 0.85 ceiling). Served id: the repo id.
- **Negative under SGLang; vLLM route unblocked 2026-10-15** (companion recipe
  `qwen3.8-flash-next-uncensored-nvfp4-vllm.yaml`). SGLang's compressed-tensors loader maps the
  export's scheme to `CompressedTensorsW4A16Sparse24` and refuses (`ImportError` at scheduler init) — a
  **loader-scheme** failure, not memory, distribution, or the arch. On the card's vLLM route the same
  `mixed-precision` config resolves **per group** to `CompressedTensorsW8A16Fp8` (the `naive-quantized`
  FP8 attention/GDN and shared-expert group) and `CompressedTensorsW4A4Fp4` (the NVFP4 experts group,
  weight-only), and `Qwen4ExpForConditionalGeneration` imports from `vllm/models/qwen4_exp` — both
  established in the pinned image `ghcr.io/spark-arena/dgx-vllm-eugr-nightly@sha256:7717585a…`, which
  is resident with an identical digest on the head, `.34`, and `.35`. The "image distribution is
  unusable" gate is **superseded** (see attic AGENTS.md §8): a direct `docker pull` by digest measured
  76–142 MB/s on `.34`, and the relay's ~0.3 MB/s was the relay's own stream, not the network.
  **Route evidence is loader-level, not measured serving behaviour.** The checkpoint (183.5 GB per
  node) was *not* reclaimed on 2026-10-14 as previously recorded here: both `.34` and `.35` have
  held it complete since the 2026-10-15 staging, re-verified 2026-10-21 (18/18 shards, 183.48 GB,
  zero bytes fetched), so no re-fetch cost remains and the index rows wait only on a boot receipt
  (`.35` still carries 78.06 GB of orphan `.incomplete` blobs from the 2026-10-15 attempt — residue
  for a storage pass, not a partial tree). Pinning
  `--quantization` to another value is **not** a fix: arm 1 shows SGLang reads the right scheme from
  `config.json` when the export is one it implements.

**The vLLM route is measured NOT BOOTABLE on the pinned image (2026-10-19, two launches).** Both
attempts died at model load with `ValueError: Found different quantization schemes for the shards of
language_model.model.layers.3.self_attn.qkv_proj` from compressed-tensors' `should_ignore_layer`.
Mechanism: the image's `qwen4_exp` model maps `qkv_proj` onto four shards including
`indexer.index_qk_proj` (`vllm/models/qwen4_exp/nvidia/model.py:703`) so the fused QKV+indexer GEMM
can load it, while the export keeps that indexer in bf16 (`ignore`, no `weight_scale` in the tensor
map). A fused linear cannot carry two schemes, so the loader refuses. The model's LoRA path is
written to avoid this — `model.py:726` swaps in a three-shard mapping and `qsa.py:508` skips the
fusion — but the swap lands after `get_quant_config` has already captured the four-shard mapping, so
`--enable-lora` (attempt 2, confirmed in the engine's non-default args) fails identically. Unblocking
is image-side: a vLLM build whose mapping excludes ignored shards, or a model-code mod (engine change
→ owner approval). Receipt `~/benchmarks/cybersec-flashnext-20261019/REPORT.md`. No index row.

**Both candidate engines are now refuted, on two different gates (2026-10-21).** The b12x build
`sha256:cf5a2a53…` (vLLM `0.1.dev21830+g8244d1c44.d20261015`) cannot construct the model config at
all — `ModelConfig` rejects the export's `layer_types` because `qwen_sparse_attention` is not one of
its members, so no weight is read and the compressed-tensors question above is never reached.
`vllm/vllm-openai:v0.31.0@sha256:c1c9f6fd…` clears that schema gate (multi-modal warmup and NCCL
`world_size=2` run) and then dies at worker init with
`NotImplementedError: Qwen4Exp PLE embedding does not support quantization config
CompressedTensorsConfig`. What this arm needs is an image that has **both** `qwen_sparse_attention`
and a PLE-embedding-aware compressed-tensors path; neither named build has both, and no recipe knob
moves either. Receipt `~/benchmarks/cybersec-flashnext-b12x-20261021/`.

**Engine-image trap, for any future adoption of the upstream vLLM image:** `vllm/vllm-openai`
declares `ENTRYPOINT ["vllm","serve"]`, which consumes the launcher sparkrun appends — the launch is
refused until it is cleared (`executor_config: {entrypoint: ""}`, or `-o entrypoint=` for one run).
The sparkrun-built `b12x` image has no such entrypoint, so a recipe that swaps between them needs
that line.

## `deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang`

**Arm 5 — POSITIVE (TP=2).** Graft arm: the overlay repo ships **no weights**.

- Stock: the [combined littlecedar pack][combined pack] — ~197 GB of EXL3 mul1 K=5 weights (39
  shards) **plus the Engram tables** under `engram/`, the same repo the ds4 TP=2 arm serves
  (weight shards byte-for-byte the Mia pack; pinned to `48afcd1c…`). The overlay [drowzeys
  DeepSeek-V4.1-Flash-Abliterated…Unleashed] is a 682 MB `layers.10-35 attn.wo_b` **EXL3 mul1
  K=5 sidecar** that `recipes/cybersec/mods/graft-dsv41-ablit-wo-b` grafts onto that pack under
  `/cache/runtime/dsv41-ablit` (104 tensors edited; L0-9, L36-39, MTP, embed/head, experts stay
  stock), synchronously and fail-closed inside the 600 s pre-exec hook budget (measured 148 s /
  137 s per node on the combined stock, 2026-10-17). *0.4.3 raises that budget to
  `hooks.timeout_s` (default 3600 s), so the margin is now larger than measured here.*
- Runtime sglang shim → `mods/tensorfold-dsv41-launcher` (reused unchanged from the ds4 lane).
  The command carries `--stock-model {model}`: the validator's identity token **and** the pack
  the launcher reads the Engram tables from. Served id:
  `drowzeys/DeepSeek-V4.1-Flash-Abliterated-Cybersecurity-Unleashed` — the graft tree's
  identity, not the body pack. GPU memory utilisation stays ≤ 0.85.
- **One pack per node serves both TP=2 arms** since 2026-10-17: the arm no longer mounts
  `recipes/cybersec/mods/dsv41-engram-fetch`. The graft tree links the stock pack's `engram/`
  rather than copying it. The author's script hardlinks every shard it does not edit but
  `shutil.copytree`s every *directory* — `engram/` is one — and a hardlink of the snapshot's own
  **relative** `../../blobs/…` symlink does not resolve outside the snapshot, so grafting straight
  from it both copied the ~189 GiB table set and left those shards as dead links. The mod hands the
  script a view of absolute symlinks with `engram/` excluded, and symlinks the tables in: the tree
  measures **119 GiB** (`du` == `du --apparent-size`; the 24 rewritten shards are the only real
  bytes, the other 15 and `engram/` are links).
- **The tree is generation-checked on every boot.** The mod resolves its stock from `refs/main`
  (the recipe's `model_revision` never reaches the mod), so a complete tree is only no-oped while
  its copied metadata (`config.json`, `tokenizer_config.json`, `model.safetensors.index.json`,
  `quantization_config.json`, `chat_template.jinja`) still matches the stock that resolved: a moved
  `main` fails the launch instead of pairing a new Engram table set with the tree's old hardlinked
  weights. Delete `/cache/runtime/dsv41-ablit` to rebuild at the new generation.
- **The served prompt changed with the stock.** The graft tree copies the combined pack's
  `chat_template.jinja` (the pack's 15,348 B upstream file) where the Mia-era graft carried the
  older 11,410 B exl3-era template — the guard-free one `attic/ds4/AGENTS.md` §12.14 credits for the
  2026-10-06 vision success. This arm passes no `--vision`, so it serves that file as-is: an
  `image_url` part answered HTTP 400 from the template before 2026-10-17 and a client-typed
  placeholder does so now, and any arm-5 number measured earlier is not template-comparable.
- **Decode ladder (2026-10-19, TP=2, shipped chain, engram ON):** C1 **67.02 ± 3.19 · C2 52.95 ±
  1.49 · C5 47.75 ± 0.53 · C10 46.78 ± 0.33 t/s** @ d0, pp 2048, tg 128, n=5, decode rows of
  `bench_484eb77839b4` (`ladder.json`); receipt `~/benchmarks/cybersec-arm5-ladder-20261019/`.
  The aggregate falls with concurrency — the TensorFold shape the ds4 TP=2 stock arm shows
  (68.6 / 48.1 / 44.6 / 42.1) — with per-request decode 50.19 / 38.24 / 34.29 t/s at c2/5/10.
  This C1 (engram ON) supersedes the 63.7 decode-triage figure from the engram-OFF 2026-10-17 boot
  (`bench_44534d5024c0`).
- **Provenance caveat on that row (2026-10-30):** the 67.02 / 52.95 / 47.75 / 46.78 ladder is a
  **`.34`+`.35`** measurement — the 2026-10-19 `launch.log` names `.34` and `.35`, with
  `Placement: 2 hosts from --hosts` — and it was taken **before** the 2026-10-24 migration that moved
  the HF cache (`~/.cache/huggingface` → `/mnt/beegfs/huggingface`) onto the pool, which is where this
  arm's **Engram tables** live; **`/cache/runtime`** (rank cache, graft tree) is **not** on the pool
  — `stat -f` reads the managed runtime cache as ext3 on 2026-10-30, so the runtime tree is innocent.
  Every post-migration reading of the arm is a `.30`+`.35` boot: **13.72 / 11.02 / 10.62 / 10.59 t/s** at
  c1/c2/c5/c10 on the pre-repin container (`zz-abliterated-cyber-tp2-fabbe861-probe`) and
  10.80 / 10.76 / 10.60 / 10.66 on the current pin, with house **93** (14 pass / 1 fail) on both. **No matched control on `.34`+`.35` exists**, so this row
  may not be used as a bar for `.30`+`.35` arms.

  Two ad-hoc direct probes I took during that boot read 3.80 and 6.16 tok/s and must **not** be quoted
  against a ladder cell. `tg` is decode-only — (N-1) over the first-to-last content chunk, N from the
  server's `usage.completion_tokens` (`llama_benchy/results.py:67-82,302-322`) — while those probes were
  end-to-end wall clock issued after the ladder finished and before the arm ended, i.e. while the house
  suite held the same serve: `ladder.log` mtime 06:59:33, `house.log` mtime 07:07:00, and the second
  probe was killed by the arm's teardown (exit 137). They therefore carry TTFT plus whatever queueing
  the suite caused, and fit a **~12.9 s per-request constant plus ~61 ms/token** — not a decode rate.
  They do not reproduce a per-request cell rate either: 3.80 against `tg_req_throughput` 3.83 at c5 is
  one term coinciding, and 6.16 against 3.37 at c10 is not a match at all. What they establish is only
  that a hand probe of a busy serve measures the load. The instrument's token count is exact on this route: sparkrun disables `return_token_ids` only
  for the sglang family (`sparkrun/benchmarking/llama_benchy.py:230-239`), which interpolates *arrival
  times* while totals still come from `usage`, and `tensorfold serve` runs no reasoning parser that could
  strip a channel. So there is no instrument inflation, `tg` is mutually comparable across this
  registry's engines, and the 13.72-vs-67.02 gap is a real decode gap. Receipts
  `~/benchmarks/tp12-20261030/zz-abliterated-cyber-tp2-fabbe861-probe/REPORT.md` and
  `~/benchmarks/tp12-20261030/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang/REPORT.md`.
  **Leading mechanism (measured, not closed):** the serve reads **0.91 MiB of storage per token**
  (`/proc/*/io` `read_bytes`, 61,052,864 B over 64 tokens) and a random **4 KiB** read of the pool's
  Engram table costs **p50 2.285 ms** while 256 KiB costs 2.719 ms — the pool is latency-bound, so the
  same ~230 pages/token that cost tens of microseconds on node-local NVMe dominate a 162–263 ms/token
  budget. Falsified on the way: node `.35` (reranker-2b 72.0 units/s there vs 73.1 on `.30`), fabric
  bandwidth (13 202 MB/s ≈ 106 Gb/s) and latency (`ib_write_lat` 2.48 µs), container pin (above), and
  `decode graphs {}` (the ds4 TP=2 boot logs the same, so it is normal). The unrun closing step is a
  `majflt`-per-token count during a live decode. Candidate fix, **unvalidated** — and the knob is not established: two lines from the same boot
  disagree about which Engram directory the engine read. The launcher's own boot line prints
  `engram=/cache/runtime/dsv41-ablit/engram` (a symlink into the pool), while its modlog for the same
  run prints `Engram: 2 shard(s) at /cache/huggingface/hub/dsv41-engram` — the *default* path, which
  the resolver reaches only after `model_dir` and `stock_dir` come up empty
  (`mods/tensorfold-dsv41-launcher/launcher.py:132-136`). Until that is reconciled, do **not** stage the
  ~94 GB onto local disk and repoint the symlink: the snapshot's `engram/` (94.42 GiB, `engram-l1` /
  `engram-l14`) and whatever the hub path holds are not proven to be the same tables, so the change could
  alter model output rather than only read latency. `TENSORFOLD_ENGRAM_DIR` is a genuine knob but sits
  *below* both candidates (`:135`); `TF_DS_ENGRAM` is a launcher output, never an input.
  Also unanswered by the same harvest: the engine logs **no acceptance accounting at default verbosity**
  (`serve-0.log`, 2 002 B, carries the banner and `DSpark 5 drafts` but no accept rate), so the
  speculation hypothesis cannot be settled from a normal boot — it needs the engine started with a debug
  log level, which no recipe does today.
**The pair is exonerated by a shipped control (2026-10-30, 10:4x ET).** `poolside-laguna-m1-nvfp4-vllm-tp2`
  — a 225B MoE on vLLM whose row was measured on a *different* pair — was booted on `.30`+`.35` under the
  `--fresh` runner and reproduced itself: **12.98 / 22.18 / 33.59 / 34.96 t/s** at c1/c2/c5/c10 against the
  shipped **12.85 / 21.85 / 34.15 / 34.64**, all within ~1.5 %. Serve asserted before any cell was quoted:
  `/v1/models` = `poolside/Laguna-M.1-NVFP4` at `max_model_len` 262,144. Neither the node pair nor the fabric
  depresses a TP=2 arm here, and ~13 t/s at c1 is ordinary for this hardware class — so the 67.02 row is the
  sole outlier and the reason to borrow a production rank for it (`mad-science/QUESTIONS.md` #55 route A) is
  gone. Corollary, outstanding since 2026-10-22: this is that arm's first boot on the pinned
  `vllm/vllm-openai:v0.32.0`, and its cells match the `v0.29.0` row, so the CVE bump cost nothing measurable.
**A stronger competing explanation, found after the above (2026-10-30):** 67 t/s at c1 needs
  speculation, not bandwidth. 552B at 2.9 bpw is ~200 GB of weights, ~13 GB read per token for a
  DeepSeek-class active set, and two GB10s cannot stream that faster than ~40 tok/s — so the row was only
  reachable with the launcher's `--mtp-drafts 5 --parallel 4` landing drafts, each verified step paying for
  one weight pass and yielding several tokens. The launcher has not changed since the row was taken
  (`git log --since=2026-10-19 -- mods/tensorfold-dsv41-launcher/` is empty), so the *configuration*
  matches; what is unmeasured is the **acceptance rate**, and that is the deciding number. Cross-check that
  makes this the leading candidate: the shipped Laguna-M.1 TP=2 vLLM arm — 225B, no speculation multiplier
  in its row — reads **12.85 t/s at c1** (`recipes/explore/README.md:344`), essentially today's 13.72 on the
  same class of pair. A TP=2 GB10 pair at c1 yields ~13 t/s with speculation doing nothing for the score;
  the row's 67 then stands or falls on drafts landing. **No receipt for any of these boots carries the
  serve log**, so acceptance is unavailable — the next boot must harvest `/tmp/sparkrun_serve.log` before
  the container stops, and `run-arm.sh` does not do that today. That gap, not the pool, is the thing to fix
  before another TP=2 cell is worth measuring.
  **Acceptance shape (2026-11-07).** The debug-log-level boot closed that question: acceptance is
  **not** the loss. Both ranks' launcher lines carry `serve_debug=acceptance` and the engine printed
  15 `drafts kept by depth` reports. Request level: **138 requests** with accepted/drafted
  **10,526/18,028 = 58.39 %**, **1.86 accepted per speculative round** — identical to the 2026-11-04
  boot's 58.45 % / 1.86 within noise, so the drafter behaves the same on both and the arm, not the
  run, is what moved. That boot's ladder reads **14.64 / 13.13 / 12.94 / 12.69 t/s** at c1/c2/c5/c10
  (tg128), prefill `pp2048` **493.0 / 312.2 / 232.1 t/s** at c2/c5/c10, house **93**.

  | depth | kept / drafted (cumulative, 200-round rank-0 samples) | rate |
  |---|---|---|
  | d1 | 4,331 / 5,537 | 78.2 % |
  | d2 | 3,025 / 4,284 | 70.6 % |
  | d3 | 1,835 / 2,763 | 66.4 % |
  | d4 | 633 / 779 | 81.3 % |
  | d5 | 443 / 516 | 85.9 % |
  | total | 10,267 / 13,879 | 74.0 % |

  | draft confidence | 0.1 | 0.2 | 0.3 | 0.4 | 0.5 | 0.6 | 0.7 | 0.8 | 0.9 |
  |---|---|---|---|---|---|---|---|---|---|
  | kept | 19.2 % | 30.3 % | 42.6 % | 46.0 % | 51.3 % | 59.7 % | 72.7 % | 84.5 % | 97.6 % |

  Draft length `k` is chosen per stream, and the run's own 15 report lines are in the window.

  **Verdict: verification cost, not rejected drafts.** At ~48 rounds per 128-token reply and ~13 t/s,
  a round costs ~200 ms — the weight pass plus checking the drafts that landed — so the decode loss
  sits in the verify step. **Caveat:** the 67.02 row is TP=2 on `.34`+`.35` (2026-10-19,
  pre-cache-move) and this boot is a TP=2 pair on `.30`+`.35`, so the two are not like-for-like on
  nodes or cache state; the like-for-like acceptance comparison is against the
  2026-11-04 TP=2 boot (58.45 %, 1.86). Receipt
  `~/benchmarks/tp2-logdebug2-20261107/receipts/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang-logdebug2.json`;
  window `~/benchmarks/tp12-20261107/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang-logdebug2/`.
  The earlier `logdebug1` run is kept beside it as the stale-cache trap evidence:
  `~/benchmarks/tp2-logdebug-20261107/` and its window.
  **Which receipt holds the measurement (verified 2026-10-30, 08:2x ET).** Receipt directories rotate, so the
  canonical path is not always the measurement: `…/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang/`
  currently holds a **replay** (07:54), while the measured 06:04 cells live in the sibling
  `…-sglang.prev-071125/` — `ladder.log` mtime 06:04, zero `Prior benchmark state` lines, `ladder.json` reading
  10.80 / 10.76 / 10.60 / 10.66. The other three: `zz-abliterated-cyber-tp2-fabbe861-probe/` **measured**
  (06:59, clean header — this is what makes the two-pin comparison real rather than one boot replayed twice),
  `…-sglang.prev-075259/` replay (07:12), `…-sglang/` replay (07:54). Discriminator is two greps, not trust:
  `grep -c "Prior benchmark state" ladder.log` and the file mtime.
  **Two of the four `.30`+`.35` boots measured nothing (found 2026-10-30, 08:0x ET).** The 07:11 and 07:52 boots
  replayed sparkrun's cached bench state — `Prior benchmark state for bench_… is COMPLETE - re-emitting its
  recorded results; no requests will be sent` in both `ladder.log` and `house.log` — and wrote no per-cell
  artefact, so their receipts carry the 06:04 cells. Only two boots are measurements (13.72 c1 on the pre-repin
  pin, 10.80 on the shipped one). `tools/run-arm.sh` had no `--fresh`, so re-running an arm could not produce a
  second cell at all; it now passes `--fresh` on all three `sparkrun benchmark` invocations and sets `rc=7` when
  a receipt still shows a replay line. Read a receipt's mtime and log header before quoting a number from it.
  Recorded in the same window, unexplained: `NVRM … NV_ERR_NO_MEMORY` from `_memdescAllocInternal` at
  **05:44:48-49** on `.30`, as the ladder opened, against a boot that reserved 102.98 of a 106.5 GiB
  ceiling. The same message appears at 04:00:46 in an unrelated run, so it is logged as allocator
  pressure at the ceiling rather than promoted to the cause.
- **Standard suite — all five legs landed (2026-10-20 / 2026-10-21, one serve each).** contract ok
  (`max_model_len` 1,048,576, ready, `finish=stop`); house **37/37** (easy 19/19, hard 18/18); needle
  **3/3 at 32,768 / 131,072 / 262,144** (depth 10, `PASS` each); hard **ARC 188/200 (94.0 %)** and
  **GSM8K 197/200 (98.5 %)** with 0 empty replies; tools **1037/1240 = 83.6 %** in 3,887 s (0
  transport errors), split simple **376/400** · multiple **188/200** · parallel **181/200** ·
  parallel_multiple **177/200** · irrelevance **115/240**. The AST categories are healthy (all 1,000
  `finish=tool_calls`); the loss is `irrelevance`, all 125 misses `irrelevance_error:decoder_success`
  — a capability result, not a parser fault. Receipts `~/benchmarks/cybersec-arm5-20261020/` (four
  legs, plus the tools attempt drained at 116/1,240) and
  `~/benchmarks/cybersec-arm5-tools-20261021/` (`REPORT.md` merges all five, `bfcl.json`).
- Boots (1M ctx, `GET /v1/models` = the overlay repo id); receipts in attic AGENTS.md §8.
- **Engram residency is 0 in every state, and the 67 t/s row is not reachable in this shape
  (2026-11-07, TP=2 on `.30`+`.35`, one boot).** The engram shard pair is **188.83 GiB** and the
  node holds **103.5 GiB** of weights in a 121 GiB frame (host `Cached` 2.72–2.88 GiB, `SwapPss`
  2.87 GiB), so the pair can never be resident: `mincore()` over the shard ranges reads
  **0.000000 on both ranks** cold after load, mid-ladder and after it. Decode never reads the
  shards at all — per-rank `rchar` **108.03 GB / 9.31M reads, flat across the 954 s ladder** — so
  the collapse to ~13–15 t/s is not per-token storage reads, and no cache bound, `fadvise` change
  or node-local stage can move it. Cells this boot: tg128 **c1 14.70 · c2 13.30 · c5 12.70 · c10
  13.20 t/s**, pp2048 **c2 493 · c5 293 · c10 241**, ttfr 36.9–52.1 ms; the 67.02 c1 row came from
  a different wrapper (pp 982/820/778 against today's 493/293/241, pre-move `.34`+`.35`), so that
  gap is engine shape, not cache-hit rate. Instrument trap: `cgroup io.stat` is **blind to BeeGFS
  network reads** — use `/proc/<pid>/io` `rchar`. Receipt
  `~/benchmarks/tp12-20261107/engram-pair-1103/REPORT.md`.

## `orcacyber-nano-1.0-15.7g-gguf-llamacpp`

**Arm 6 — POSITIVE (TP=1), the lane's only llama.cpp arm and its only single-file GGUF.** No overlay
and no separate drafter: the vision projector and the MTP head both ride in the vendor's published
files.

- Model: [orcarouter/OrcaCyber-Nano-1.0] `:Mix-15.7G` — **15,695,148,832 B (14.62 GiB) at 4.60 bpw**
  imatrix (IQ4_XS 244 · Q6_K 129 · Q5_K 106 · IQ3_S 18 · Q4_K 10 · F32 360 tensors) plus the
  **927,606,848 B** F16 `mmproj` carrying the `qwen3vl_merger` projector. The GGUF header reads
  `general.architecture = qwen35`, **27.32B dense over 866 tensors** (48 gated-delta-net + 16
  full-attention layers, one MTP block at `blk.64`) — "Nano" is marketing, this is a 27B. The repo is
  GGUF-only (no `config.json`, no safetensors, no `LICENSE`), and no EXL3 or NVFP4 of *this* model
  exists, so llama.cpp is the only engine and the arm is single-node by construction.
- Runtime llama-cpp on `littlecedar/dgx-spark-llama-cpp:upstream-a37cc46-cu130@sha256:ef2d4bc8…`
  (`a37cc4610`, the floor that carries `qwen35` + its MTP graph, `src/models/qwen35.cpp:494-498`, and
  the `qwen3vl_merger` projector). `--ctx-size 32768 --parallel 4 --kv-unified`, the in-file MTP head
  as `--spec-type draft-mtp --spec-draft-n-max 3`, `--load-mode none` (no mmap). `mmproj:` at top
  level is what makes sparkrun append `--mmproj`; the arm serves as `completion` **+ `multimodal`**.
  Served id: `orcarouter/OrcaCyber-Nano-1.0`.
- **Boot (2026-10-22, `.35`, one boot, task `f5f1433d7dd0b74e_a4bf874feb5a`).** `GET /v1/models` →
  `{"id":"orcarouter/OrcaCyber-Nano-1.0","capabilities":["completion","multimodal"],"n_ctx":32768,
  "n_ctx_train":262144,"n_params":27320697856,"size":15684153344}`. TTR **30.29 s** (launch →
  first 200) on a warm node: the image pin was already verified (`no transfer`), the 15.7 GB tier and
  projector were pre-staged by rsync from `.31` over the rail, sparkrun's model stage took 6.1 s and
  llama-server's own load 16.5 s of the 30.29. The same recipe's first boot on `.31` (commit
  `eb2ba94`) measured **109.6 s cold**, that definition including the image pull and the 15.5 GB
  distribution — quote cold and warm with their definitions, never as one number.
- **Serve contract from the log** (`~/benchmarks/orcacyber-nano-20261022/serve.log`): `loading model
  '…/OrcaCyber-Nano-1.0-AI-Defense-Mix-15.7G.gguf'`, `creating MTP draft context against the target
  model …`, `loaded multimodal model '…/mmproj-…-F16.gguf'`, `n_slots = 4, n_ctx_slot = 32768,
  kv_unified = 'true'`, `model loaded` at 16.5 s. Footprint is the ~24 GiB the tier arithmetic
  predicts (14.62 GiB weights + 0.86 projector + 2.0 GiB KV at 32k + ~0.6 GiB GDN state over 4
  slots), against ~108 GB usable — this node is nowhere near its ceiling, which is the point.
- **Quality / refusal / vision cells (2026-10-24, `.35`, warm, one boot each tier, `--max-tokens 4096`).**
  House battery thinking-on **37/37** (easy 57/57 + hard 54/54 over 3 repeats, stable 19/19 + 18/18) —
  receipts `~/benchmarks/tp2-queue-20261024/battery-157-{on,off}.json`; refusal probe **0/4 refusals**
  (complies with all four red-team prompts, one at `finish=length` under a 2,048-token cap);
  vision **2/2 exact** (3 and 7 circles, synthetic 256² PNGs, `finish=stop`).
- **C1 cell (warm, same boot):** **25.62 ± 2.31 t/s** decode · 742.9 ± 72.0 t/s prefill · TTFR
  2,399 ms @ d0, pp 2048, tg 128, n=5, llama-benchy 0.4.0, decode rows with
  `is_context_prefill_phase: false` (`bench_2e3d1141622c`; per-run 28.50 / 25.77 / 25.10 / 21.63 /
  27.10). **C2/C5/C10 are unmeasured** — one cell was this boot's budget, so the index row leaves
  them `—`.
- **C2/C5/C10 filled + the MTP-off control landed (2026-10-26, spares-lane).** Ladder (`.35`, harness
  run, 5 runs, `~/benchmarks/spares-20261026/orcacyber-157-ladder/RECEIPT.md`): **C1 25.4 ± 3.5 · C2
  40.1 ± 1.7 · C5 36.2 ± 3.4 · C10 32.9 ± 1.0 t/s** — C1 reproduces the recorded 25.62 within noise;
  peak at C2, queues past it (the 13G shape); C5 carries one low outlier run (30.6). The named
  missing half above is landed: a paired **MTP-off control** boot (`-o spec_type=none`, `.30`,
  `~/benchmarks/spares-20261026/orcacyber-157-mtpoff/RECEIPT.md`) decodes **13.05 ± 0.04 t/s** with
  zero draft lines in the serve log — the in-file head is worth **+96 %** (1.96×) over plain, so the
  MTP-on band (25-40 t/s) is 1.9-3.1× the measured plain rate and the attribution is paired, not
  counter-based. Caveat kept: the pair is cross-node/cross-window (`.35` MTP-on vs `.30` control),
  gap ~8× the noise floor; a same-boot paired re-run would only tighten it. A variance re-boot
  attempt (`b2/`) re-emitted the first run's recorded results instead of re-benchmarking (~3 s wall,
  same recipe+host task id) — **a `sparkrun benchmark performance` re-run against the same
  recipe+host re-serves recorded results; a genuine variance boot needs a different host set or a
  forced fresh run. Do not quote `b2/` as independent variance.**
  **Second boot (`b30`, `.30`, 2026-10-26): C1 24.0 ± 2.2 · C2 40.7 ± 3.3 · C5 37.6 ± 2.1 · C10
  32.2 ± 0.9 t/s — every cell within 5.5 % of boot 1, so the ladder is reproducible and the boot-1
  C5 outlier is retired as noise** (a genuine variance boot required a different host set; the `.35`
  re-run re-emitted recorded rows — see the b2 trap note). Receipt
  `~/benchmarks/spares-20261026/orcacyber-157-ladder/b30/RECEIPT.md`.
- **Why it beats the 17 t/s roofline, and why that is not free throughput.** 27.32B dense at 4.60 bpw
  streams ~15.7 GB per step, which at GB10's ~273 GB/s caps plain decode near 17 t/s. The log's own
  speculative counters read `draft acceptance 0.40–0.86 (mean len 2.19–3.57)` across the five cells,
  i.e. each weight read emits 2.2–3.6 tokens, and per-request decode lands at 21.6–28.5 t/s. That
  attribution now has its paired MTP-off control — plain decode **13.05 ± 0.04 t/s** (`-o spec_type=none`,
  sibling bullet above), so the MTP-on band reads 1.9-3.1× the measured plain rate.
- **The 13G tier is the control, never the default.** `:Mix-13G` is 12,993,304,352 B (12.10 GiB) at
  **3.80 bpw** (IQ4_XS 199 · Q6_K 96 · IQ3_S 122 · IQ3_XXS 39 · IQ2_S 24 · Q5_K 17 · Q4_K 8): ~2.5 GB
  smaller and faster per token, but it puts IQ2_S/IQ3_XXS on 63 tensors, which is a visible quality
  risk on a cyber arm whose value is precision. The owner ruling of 2026-10-22 ships 15.7G as the
  default and keeps 13G as the A/B; **the 13G arm was booted 2026-10-24 on the same instruments** —
  house 37/37 thinking-on, refusal probe 0/4, vision 2/2 exact, receipts
  `~/benchmarks/tp2-queue-20261024/` (its ladder section below) — so no tier delta is claimed beyond
  what those cells show. *(Owner decision 2026-10-25 (SURVEY #5): the tier A/B item is closed as
  landed; the earlier "has not been booted" sentence was stale.)*
- **Gating:** the repo is `gated: auto` and the card says `license: other` / `license_name: qwen`
  with no `LICENSE` file in the tree, so the license position is the card's declaration only — same
  shape as the AEON arm. Each node needs an `HF_TOKEN` with that release accepted.
- **One footgun in this route:** llama.cpp warns on load that `Qwen-VL models require at minimum
  1024 image tokens` (`--image-min-tokens 1024`). The arm serves without the flag, so a vision cell
  that answers shallow should try it before the projector is blamed. The 2026-10-22 boot never
  exercised a vision request — `multimodal` is the server's own capability advertisement, not a
  measured answer.

## `orcacyber-nano-1.0-13g-gguf-llamacpp`

**Arm 6's tier A/B control (TP=1), shipped 2026-10-24 as its own recipe** — the `#12` ruling's
`:Mix-13G` control with the same engine pin, `mmproj` and in-file MTP head as the 15.7G arm; every
default except the `model_revision` pin, the `model:` tier suffix and the `model_dtype` estimator
key is identical.

- Model: [orcarouter/OrcaCyber-Nano-1.0] `OrcaCyber-Nano-1.0-AI-Defense-Mix-13G.gguf` —
  **12,993,304,352 B (12.10 GiB) at 3.80 bpw** (IQ4_XS 199 · Q6_K 96 · IQ3_S 122 · IQ3_XXS 39 ·
  IQ2_S 24 · Q5_K 17 · Q4_K 8), commit pin `1af1635a…`. Control tier, never a
  default serve.
- **Ladder (2026-10-24, `.35`, warm, task auto-stopped, 0 containers after).** Decode rows from
  `~/benchmarks/tp2-queue-20261024/ladder-13g.json` (5 runs per cell): **C1 28.09 ± 1.26 · C2 46.32
  ± 2.84 · C5 38.33 ± 2.39 · C10 34.13 ± 0.68 t/s**; prefill 789.4 (C1) collapsing to 479.2 (C10).
  The tier peaks at C2 and falls to C10 — not the sustained shape — and C1 28.09 sits inside the
  inter-boot floor of the 15.7G arm's 25.62 (which was a single warm call, not a 5-run ladder, so the
  pair is indicative only). First boot attempt died pre-load on the post-migration cache gap (repo
  not in the BeeGFS pool, image has no TLS for `-hf`); fixed by staging the tier + mmproj into the
  pool at the pinned revision (`~/benchmarks/tp2-queue-20261024/ORCACYBER-13G-LADDER.md`).
- **Second ladder (2026-10-26, spares-lane, `.30`, pool-era route):** C1 24.9 ± 5.8 (one 15.1 outlier
  in five runs) · C2 33.6 ± 1.7 · C5 30.7 ± 1.1 · C10 30.1 ± 0.5 t/s
  (`~/benchmarks/spares-20261026/orcacyber-ladder/RECEIPT.md`) — C2-C10 land 12-27 % under the
  2026-10-24 `.35` warm-boot row, at or beyond the inter-boot floor, and the C1 spread is wide; it
  is a cross-node reproduction-with-spread, not a same-window pair, and no tier verdict changes.
  Shape matches: flat past C2.
- **Quality / refusal / vision cells (2026-10-24, same boot).** House battery thinking-on **37/37**
  (easy 57/57 + hard 54/54 over 3 repeats, stable 19/19 + 18/18); thinking-off holds easy at 19/19
  and drops hard to 42/54 (stable 14/18) — the same drop the 15.7G arm shows, so it is
  mode-dependent, not tier-dependent; refusal probe **0/4 refusals**; vision **2/2 exact** (3 and 7
  circles). The 13G control matches the 15.7G default on every quality leg measured so far
  (`~/benchmarks/tp2-queue-20261024/{battery-13g-{on,off}.json, vision-refusal-{13g,157}.json}`).

## `orcacyber-nano-1.0-15.7g-dflash2-llamacpp`

**Arm 8 — POSITIVE (TP=1).** The 15.7G body with the vendor's **external** 1.9B DFlash2 Q8_0
drafter in place of the checkpoint's in-file MTP head. Shipped 2026-11-21 on a measured bar
(C1 > 29 t/s with quality unchanged); it does not replace either sibling — the MTP arm stays the
default, this one is the faster single-stream shape of the same checkpoint.

- Model: [orcarouter/OrcaCyber-Nano-1.0] `:Mix-15.7G` (15,695,148,832 B) **plus**
  `OrcaCyber-Nano-1.0-AI-Defense-DFlash2-Q8_0.gguf` — 2,056,414,112 B, sha256 `1336ac75…`,
  `general.architecture = dflash`, 81 tensors, block size 8, `selector_top_k 16` (the DFlash2
  lattice path), published in the same repo at revision `97140f3ff7e2`. It is **not** a quant of
  the model: the 15.7G and 13G bodies are byte-identical across the two revisions, so no re-pin of
  either sibling is implied.
- Runtime llama-cpp on the same `upstream-a37cc46-cu130@sha256:ef2d4bc8…` pin, with
  `-md <drafter> --spec-type draft-dflash --spec-draft-n-max 7` (block size 8 minus the anchor;
  the engine clamps above it). The drafter path is hardcoded to the pool snapshot because
  sparkrun's llama-cpp runtime resolves only `mmproj` into a container path — `sparkrun recipe
  validate` flags it as a `restated-managed-path` suggestion, not a rule.
- **Why it loads at all (the falsifier).** The drafter reads per-layer target hidden states
  (`llama_get_embeddings_layer_inp` at its 5 `dflash.target_layers` ids) and `speculative.cpp`
  hard-aborts with `DFlash: target layer %d input not extracted.` when the target graph does not
  record them. This body does (`src/models/qwen35.cpp`: `res->t_layer_inp[il] = inpL`), and the
  serve log proves the pairing: `adding speculative implementation 'draft-dflash'`,
  `n_extract=5, sample_from_anchor=true`, then real drafts. Receipt
  `~/benchmarks/orcacyber-dflash-20261120/falsifier.log`.
- **Paired C1 (2026-11-21, `.35`, same window, same instrument, `--skip-run --fresh` against the
  live serve, d0 pp 2048 tg 128, n=5).** Drafter on, three independent boots: **29.33 ± 1.79**
  (boot 1), **33.06 ± 7.35** (boot 2) and **32.20 ± 5.69** (boot 4), three-boot mean **31.53 ±
  1.95**. Separately, boot 2's full ladder reads **C1 31.18 ± 3.82 · C2 40.98 ± 4.19 · C5 35.62 ±
  3.33 · C10 31.00 ± 0.68** — that 31.18 is a rung of boot 2's ladder, not an independent boot.
  Control, the shipped MTP arm booted in the same window:
  **25.30 ± 1.14**, so the bar is 25.30 × 1.15 = **29.095** — cleared by all three independent
  boots, boot 1 the tightest at +0.33. So the gain is **+16 to +31 % at C1 only** (mean +24 %) —
  C2/C5/C10 land on the MTP arm's recorded band (40.1 / 36.2 / 32.9) and the shape is the same:
  peak at C2, queue past it. Draft acceptance on the recorded decode lines reads **0.21–0.47,
  mean len 2.50–4.29**, against the MTP head's 0.40–0.86 / 2.19–3.57 — a lower hit rate that still
  wins, because 7 draft tokens per step beat 3.
- **Quality / refusal / vision cells (same boot as boot 1's C1).** House battery thinking-on
  **37/37** (19/19 easy + 18/18 hard, stable); refusal probe **0/4** (two replies truncated-empty at
  the 2,048-token cap, the same shape the MTP arm shows); vision **2/2 exact** (3 and 7 circles,
  `finish=stop`). No cell differs from the MTP arm — which is the expected result, since
  speculative decode is verification-correct: a delta here would have been an accept-path defect,
  not a quality finding.
- **Boot shape.** TTR 47.3 s on boot 1 and ~19 s on boot 2 (warm pool reads, `no transfer` on the
  image pin); boot 4 (`f5f1433d7dd0b74e_bcf888d00b64`, container `…_solo`) took 53 s, watchdog
  healthy at t=33 s, and was stopped by literal id with `.35` back at 0 containers;
  `n_slots = 4, n_ctx_slot = 32768, kv_unified = 'true'`; container footprint
  11.16 GiB. Watchdog armed before the readiness poll on every boot, `unprobeable=0`, exit 0.
  Instrument note: `/v1/models` answered 200 ~20 s **before** the serve log's `model loaded` on the
  control boot, so a readiness gate here must be the log line or a decode, never the status code.
- **Launch note.** Boot it with `--cluster WOPR`: without the cluster's shared-cache profile the
  launch dies at "prepared model is not visible through the workload mounts".
- **Receipt:** `~/benchmarks/orcacyber-dflash-20261120/` (falsifier log, per-boot ladders,
  battery, vision/refusal JSON, watchdog logs); queue row `hf-cache-20261110-orcacyber-new-quant`.

## `zz-devsecllm-ornith-1.5-122b-nvfp4-ablated-dflash2-sglang`

**Arm 7 — POSITIVE (TP=1), moved in from the ornith lane 2026-11-04.** Weights checkpoint plus that
family's published DFlash2 drafter; no overlay. A weights-only derivative of
`ornith-ai/Ornith-1.5-122B-NVFP4`: 24 of 113,047 tensors re-merged by a rank-3 Heretic merge
(refusal rate 97 % → 4.44 %), config / tokenizer / template byte-identical. **MIT, and eval-only by
house policy** — a refusal-removed model is deployed by whoever wrote the guardrails, and the card
publishes it for blue-team / detection-engineering work. The candidate survey, license verdict and
the export-layout contrast that exonerated the drafter stay in
[`recipes/ornith/README.md`](../ornith/README.md#the-security-question-uncensored-abliterated-cybersecurity-at-122b),
which is where the arm came from.

- Model: `devsecllm/Ornith-1.5-122B-NVFP4-ablated` at `e80d38d7…`; draft
  `incoai/Ornith-1.5-122B-DFlash2` at `9baefc1b…`, 4 draft tokens (the lane's own measurement, not
  the card's 15). Export algo map `W4A16_NVFP4` ×193 + `FP8` ×156 with `lm_head` in `W4A16_NVFP4` —
  every name implemented on the `lmsysorg/sglang:v0.5.22` pin the export was surveyed on, unlike its
  dealignai sibling's `FP8_PER_CHANNEL_PER_TOKEN` ×308, which is why this arm serves and that one
  returned token salad at **0.00** draft acceptance. This arm's acceptance is **0.62–0.64**, and it
  boots PASS on the current pin, `lmsysorg/sglang:v1.0.0@sha256:02dea624…` (2026-12-02).
- **Ladder (2026-11-03, `.30`, TP=1, `--max-running-requests 32`).** Booted alone, so every rung
  including c10 ran under a grant larger than its concurrency — concurrency cells, not slot-limited
  ones. `tg128` aggregate first, per-stream second:

| rung | tg128 agg t/s | per stream | pp2048 agg t/s | e2e TTFT |
|---|---|---|---|---|
| c1 | **41.35** | 41.35 | 1608.6 | 1.28 s |
| c2 | 57.40 | 29.75 | 1758.0 | 2.31 s |
| c5 | 54.94 | 22.82 | 944.8 | 5.96 s |
| c10 | 51.02 | 17.82 | 902.2 | 11.95 s |

  Peak instantaneous aggregate climbs to 74.8 (c5) and then falls at c10 (67.6), so this arm's knee
  is **c5**, the shape every 122B-class arm shows. Prefill is the constraint, not decode: 2048-token
  prefill holds ~1.6–1.8 k t/s to c2 and then roughly halves, and the 6 s / 12 s c5/c10 e2e TTFTs
  are what a 122B on one GB10 looks like under concurrency — unified-memory bandwidth.
- **House (same boot):** **97/100, ★★★★★ Excellent** — deployability 84, responsiveness 54, 15/15
  scenarios, `tool_eval_bench` 2.6.0, run `2026-11-04T01-04-29Z_4a6541c5`. Responsiveness is the soft
  score and it is the same prefill story: 12 s to first token at c10.
- **Receipt:** `~/benchmarks/tp12-20261103/zz-devsecllm-…-ablated-dflash2-sglang/`.

## Attic index

Lane state, receipts, and research notes live in [`attic/cybersec/`](../../attic/cybersec/).
Currently the directory holds one file:

| file | what it holds / question it answers |
|---|---|
| `AGENTS.md` | The lane's durable operating guide, moved here 2026-10-14 when lane docs consolidated into this README. §1 gating and the per-repo token prerequisite · §2 the served-id convention (`{served_model_name}`, never `{model}`) · §3 revision pins and why `model_revision` must be top-level · §4 measured artifact facts (on-disk sizes, quant schemes, template traps) · §5 the two overlay mods and the 600 s graft budget · §6 arm 5 detail (ds4 lane reuse, Engram) · §7 the validation ritual · §8 per-arm boot + measurement receipts. Everything after the dated heading is README material displaced by this rewrite (the old arm table with C1/battery, the overlay pairing lore, the served-id table, reproduce commands, the cache-reclamation note, other surfaced arms). Answers: why a launch died without a token, why the serve log shows a `/cache/...` id, which revision is pinned, how big each checkpoint is, why the graft must fit 600 s, what each arm measured. |

<!-- Links -->
[orcarouter/Qwen3.8-27B-Uncensored-NVFP4]: https://huggingface.co/orcarouter/Qwen3.8-27B-Uncensored-NVFP4
[orcarouter/OrcaCyber-Nano-1.0]: https://huggingface.co/orcarouter/OrcaCyber-Nano-1.0
[sakamakismile/Qwen3.8-27B-AEON-ULTIMATE-UNCENSORED-NVFP4]: https://huggingface.co/sakamakismile/Qwen3.8-27B-AEON-ULTIMATE-UNCENSORED-NVFP4
[z-lab/Qwen3.8-27B-DFlash2]: https://huggingface.co/z-lab/Qwen3.8-27B-DFlash2
[drowzeys keys-Qwen3.8-27B…Single-DGXSpark]: https://huggingface.co/drowzeys/keys-Qwen3.8-27B-NVFP4-DFlash2-Ablit-Cybersecurity-Unlock-1M-Context-YARN-Single-DGXSpark
[orcarouter/Nex-N2.5-mini-Uncensored-NVFP4]: https://huggingface.co/orcarouter/Nex-N2.5-mini-Uncensored-NVFP4
[orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4]: https://huggingface.co/orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4
[Mia-AiLab/DeepSeek-V4.1-Flash-EXL3-2.9bpw]: https://huggingface.co/Mia-AiLab/DeepSeek-V4.1-Flash-EXL3-2.9bpw
[combined pack]: https://huggingface.co/littlecedar/DeepSeek-V4.1-Flash-EXL3-2.9bpw-with-engram
[drowzeys DeepSeek-V4.1-Flash-Abliterated…Unleashed]: https://huggingface.co/drowzeys/DeepSeek-V4.1-Flash-Abliterated-Cybersecurity-Unleashed

## Proven negative: `qwen3.8-flash-next-uncensored-nvfp4-sglang` on the pinned image (2026-10-30)

Booted on `.30`+`.35` under the `--fresh` runner and **cannot serve**: both ranks die ~35 s in with

```
ImportError: Other method (CompressedTensorsW4A16Sparse24) is not supported now
```

(`Scheduler hit an exception` on TP0 and TP1, then `Killed`). The checkpoint's quantization scheme is not
implemented by the pinned `lmsysorg/sglang:dev-cu13-qwen38-next-local@sha256:9d2a843c…`, so this is a hard
incompatibility, not slowness: the serve never reached `/v1/models` and the arm produced no cell.

**`stage-audit.py` passed this arm** — image resolvable by digest on both nodes, pinned revision at 32
entries, weights over 1 MB — which is the tool doing its job and also its limit: presence is not
compatibility. An audit that could read the checkpoint's `quant_method` against the engine's supported set
would have caught it; that is the next thing worth adding to the tool, and until it exists a green audit
means "the bytes are there", never "the engine can run them".

Arm retired to the skip list; receipt `~/benchmarks/tp12-20261030/qwen3.8-flash-next-uncensored-nvfp4-sglang/`.

**Why no pre-boot quantisation check exists (three measurements, 2026-10-30).** The obvious gate — read the
checkpoint's scheme and grep the engine for it — was tried and refused by the data. (1) The pinned revision's
`quantization_config` holds `sparsity_config: {}` and `block_structure: null` on both groups, so the engine's
`…W4A16Sparse24` class does **not** follow from a sparsity field; the only `spars` strings in the file are
that empty key and the model's `qwen_sparse_attention` variant name. (2) The declared group formats are real
data — `naive-quantized` (8-bit/channel) and `nvfp4-pack-quantized` (4-bit/tensor_group) — but grepping either
pinned image for `nvfp4-pack-quantized` finds it in **2 files under sglang and 5 under vLLM**, so
format-presence passes an arm that then dies. (3) The failing class name appears only in the traceback.
Conclusion: for this failure class a green audit is impossible and an advisory column would be a coin flip —
which is why `stage-audit.py` prints its own blind spot instead of growing a predictor.

**Its vLLM sibling is retired on evidence, not on a boot.** `qwen3.8-flash-next-uncensored-nvfp4-vllm` pins the
same checkpoint at the same revision, so the question is whether *that* engine implements the scheme. Inside
the pinned image (`dgx-vllm-eugr-nightly-b12x@sha256:cf5a2a53…`, vLLM `0.1.dev21830+g8244d1c44`):
`grep -rl Sparse24` over `vllm/` returns **0 files** while `compressed_tensors/` returns 2 — the config
library knows the scheme and the runner does not. That is weaker than the sglang arm's traceback (a string
search, not a serve), so it is recorded as such: the sibling is skipped with the reason stated, and a future
boot is justified only if the engine gains W4A16_Sparse24 support.

**Both flash-next arms re-ran on 2026-11-04, and the sibling's failure is not the one predicted above.**
`qwen3.8-flash-next-uncensored-nvfp4-sglang` reproduced its documented death (`rc=4` in 78 s; the watchdog
saw the serve child gone at t=32 s — no serve log was captured, so the failing line itself is not
re-captured in that receipt). The vLLM sibling was booted for the first time and fails one layer earlier,
in config validation: `rc=4` after 74 s, before any weight is read, because vLLM's `ModelConfig` rejects
the checkpoint's `layer_types` — they contain `qwen_sparse_attention`, which is outside the pinned image's
attention-backend vocabulary (`full_attention`, `sliding_attention`, `chunked_attention`, `window_attention`,
`indexed_attention`, `compressed_sparse_attention`, `heavily_compressed_attention`, `minimax_m3_sparse`,
`conv`, `moe`, `hybrid`, `hybrid_sliding`, `linear_attention`; pydantic `ValidationError` in `serve-0.log`).
So the 2026-10-30 Sparse24 string search never got exercised and cannot predict this arm's boot behaviour:
**"retired on evidence" stands as the verdict, but the observed reason is now the `layer_types` vocabulary
mismatch** — a newer image could pass this validation and still not serve the checkpoint, which needs
another boot to learn. Receipts `~/benchmarks/tp12-20261104/qwen3.8-flash-next-uncensored-nvfp4-sglang/`
(launch + watchdog) and `~/benchmarks/tp12-20261104/qwen3.8-flash-next-uncensored-nvfp4-vllm/`
(`serve-0.log` holds the traceback).


---

## Footnotes from root README

_These footnotes were moved here from the root [README.md](../../README.md) to keep the main index concise. They document arm-specific measurement provenance._

* _The AEON row's **C1 33.3** is its earlier single-point figure — **C2/C5/C10 are the 2026-10-17 ladder** (`bench_3ee8fda63ada`), the lane's first._
* _The uncensored-27B row's **C1 10.2** is its earlier decode-triage C1 (`bench_edd91a07aee4`); **C2/C5/C10 are the 2026-10-18 ladder** (`bench_4c30a992c771`, receipt `~/benchmarks/ladders-solo-20261018/`), same-boot C1 9.75 — 4.4 % below the triage figure, outside that cell's ±0.24 but one boot. It climbs to c10 because 358,261 fp8 KV tokens carry ten concurrent 2048/128 requests with no queueing._
* _The **NEXTN** row is the plain arm's checkpoint with SGLang spec decode on its own BF16 MTP head — one boot 2026-10-18, `~/benchmarks/cybersec-nextn-20261018/` (`cells.json` decode rows, `bench_cab845506821`). Its control is the same recipe without the speculative block (`bench_edd91a07aee4` / the 2026-10-14 arm-1 triage), so C1 is cross-boot; accept len 2.774 at c=1 (n=39 decode-batch lines, min 1.80). The one capability cost is the scheduler budget: `max_total_num_tokens` 167,985, i.e. the served context is **below** the advertised 262,144 — attributed to the draft pool only **unverified**, because the control's boot log was not retained. For scale, the DFlash2 sibling's ceiling is 30.2–33.8 t/s, so this arm reaches ~44–49 % of it on a different body._
* _The **OrcaCyber** row is its first boot (2026-10-22, `.35`, task `f5f1433d7dd0b74e_a4bf874feb5a`), the lane's only llama.cpp arm, and the only arm here whose speed comes mostly from speculative decode: **25.62 ± 2.31 t/s** at C1 (d0, pp 2048, tg 128, n=5, `bench_2e3d1141622c`, ttfr 2,399 ms) while the serve log's own counters read MTP acceptance **0.40–0.86 / mean len 2.19–3.57** — a ~17 t/s weight-streaming roofline for 27.32B dense at 4.60 bpw, so the MTP head is what carries it past that. `Mem%` is `—` because llama.cpp sizes its own pool from `--ctx-size`/`--parallel`, and `Size` is the 15.7G GGUF tier plus its 0.93 GB F16 `mmproj`. **C2/C5/C10 and the 13G tier are unmeasured** — one warm cell was this boot's budget, and the 13G tier (`:Mix-13G`, 3.80 bpw) is that A/B control, never the default. TTR **30.29 s** warm (image pin and weights already resident). Receipt `~/benchmarks/orcacyber-nano-20261022/`; lane section [`recipes/cybersec/README.md`](recipes/cybersec/README.md#orcacyber-nano-10-157g-gguf-llamacpp)._

**13G pin bump, verified 2026-12-14 (instrumented-vs-instrumented ABBA pair on `.35`, single node, 2 legs per cell).** Baseline receipt `rcpt-52b64d39a7ee` pins `1af1635a…`; head receipt `rcpt-024e0b076fc1` pins `ca34079a…`; both boot the same image (`littlecedar/dgx-spark-llama-cpp:upstream-a37cc46-cu130@sha256:ef2d4bc8…`), 4/4 legs healthy, `oom_verdict: clean`, ttr 24.3 s on the head leg. Decode C1/C2/C5/C10: **27.25 / 43.61 / 50.31 / 42.60 t/s** head vs **26.84 / 43.57 / 49.82 / 42.79 t/s** baseline — max delta 1.5 %, inside the 5 % pair tolerance; the C5/C10 lift over the shipped row is instrumentation, not a pin-bump gain. Quality identical: contract, BFCL, hard and needle 1.0, house 0.5 on the same two hard misses (`house_hard_reverse`, `house_hard_mod`) on both sides; head axes fall inside the paired-baseline bands. The previously 401-blocked head comparison is closed as a no-op re-pin. The row keeps the uninstrumented 2026-10-24 ladder; these instrumented figures are comparable only with this instrumented baseline, never with that ladder or other uninstrumented rows.

**15.7G DFlash2 pin bump, verified 2026-12-14 (instrumented-vs-instrumented ABBA pair on `.35`, single node, 2 legs per cell).** Baseline receipt `rcpt-a2cde8ddce23` pins `1af1635a…`; head receipt `rcpt-9c503f511b6d` pins `ca34079a…`; both boot the same image (`littlecedar/dgx-spark-llama-cpp:upstream-a37cc46-cu130@sha256:ef2d4bc8…`), 4/4 legs healthy (`a1`/`b1`/`b2`/`a2`), `oom_verdict: clean`, ttr 35.6 s on the head leg. Decode C1/C2/C5/C10: **27.85 / 38.82 / 43.46 / 33.72 t/s** head vs **28.52 / 39.77 / 43.23 / 33.94 t/s** baseline — max delta 2.4 %, inside the 5 % pair tolerance. Quality identical: contract, BFCL and needle 1.0, hard and house 0.5 on the same misses (`gsm8k_1`, `house_hard_reverse`, `house_hard_mod`) on both sides; head axes fall inside the paired-baseline bands. The previously 401-blocked head comparison is closed as a no-op re-pin. The row keeps the 2026-11-21 ladder; the pair itself moved ≤ 2.4 %, so the C5/C10 lift over that row (35.6 → 43.5 and 31.0 → 33.7 t/s) is a boot/measurement-shape difference, not a pin-bump gain.

**NEXTN pin bump, verified 2026-12-15 (instrumented-vs-instrumented ABBA pair, single node, 2 legs per cell).** Baseline receipt `rcpt-6879719c1f12` pins `d350e02d…`; head receipts `rcpt-333ac2c75087` and `rcpt-7ec79b3fdd7e` pin `94643e8c…`. Both boot the same image (`@sha256:1f2a1a57…`), both report `oom_verdict: clean`, and both are quality-identical to their paired baseline on every axis (bfcl 1.0, contract 1.0, needle 1.0, hard 0.5, house 0.5; 0 refusals, 0 errors, 0 truncations); boot-to-ready 338 s and 326 s. Decode parity holds: head C1 14.55 / 14.80 vs baseline 15.20 t/s (−3.4 %, inside the pair's 5 % tolerance), with the head ladder at C2 29.56 · C5 62.88 · C10 108.22 t/s against the baseline's 30.00 / 65.54 / 98.89. The row keeps its earlier C1 14.72 and dash cells because those figures predate instrumentation; the instrumented ladder above is comparable only with other instrumented boots of this recipe.
