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
- [nex-n2.5-mini-uncensored-nvfp4-sglang](#nex-n25-mini-uncensored-nvfp4-sglang)
- [orcacyber-nano-1.0-13g-gguf-llamacpp](#orcacyber-nano-10-13g-gguf-llamacpp)
- [orcacyber-nano-1.0-15.7g-dflash2-llamacpp](#orcacyber-nano-10-157g-dflash2-llamacpp)
- [Attic index](#attic-index)

## Gating and the token prerequisite

**Every arm is gated on the Hub (`gated: auto`)** — the SGLang/vLLM arms, arm 1's NEXTN
sibling (which serves arm 1's repo), and the GGUF repos. A distributed registry cannot assume an
`HF_TOKEN`, so the prerequisite is explicit here and in every recipe's `metadata.caveats`:

- each runner node needs an `HF_TOKEN` whose user has **accepted that repo's release**.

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

## Attic index

Lane state, receipts, and research notes live in [`attic/cybersec/`](../../attic/cybersec/).
Currently the directory holds the lane guide, the archival manifest, and the retired arms:

| file | what it holds / question it answers |
|---|---|
| [`ARMS-MANIFEST.md`](../../attic/cybersec/ARMS-MANIFEST.md) | The archival manifest: the arms retired on 2026-12-15 under the 20 TB pool cap, on 2026-12-21 and 2026-12-23 under recipe conservation, and in batch `retire-abac56e6a401`, their ranked-list lines, and where their facts now live. |
| `zz-devsecllm-ornith-1.5-122b-nvfp4-ablated-dflash2-sglang.yaml` | Archived arm (retired 2026-12-15 under the 20 TB pool cap, frozen ranked list `retire-949b4908.json`): the eval-only abliterated 122B NVFP4 DFlash2 arm, ranked #5 (score 58.8, 77.7 GB). Its ladder and house numbers stay in git history and the receipt cited in its manifest row. |
|[`orcacyber-nano-1.0-15.7g-gguf-llamacpp.yaml`](../../attic/cybersec/orcacyber-nano-1.0-15.7g-gguf-llamacpp.yaml) | Archived arm (retired 2026-12-23 under recipe conservation for PR #840): the 15.7G OrcaCyber-Nano llama.cpp arm, ranked first among eligible cybersec arms at the base (score 34.7, verdict failed). Its measurements and receipts stay in the manifest and git history. |
| [`deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang.yaml`](../../attic/cybersec/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang.yaml) | Archived arm (retired 2026-12-21 in batch `retire-abac56e6a401`): the TP=2 grafted DeepSeek-V4.1-Flash abliterated arm, score 41.3, verdict healthy. |
| [`qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang.yaml`](../../attic/cybersec/qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang.yaml) | Archived arm (retired 2026-12-21 under recipe conservation): the AEON-body cyber-unlock Qwen3.8-27B DFlash2 arm, score 35.3, verdict healthy. |
| [`qwen3.8-flash-next-uncensored-nvfp4-sglang.yaml`](../../attic/cybersec/qwen3.8-flash-next-uncensored-nvfp4-sglang.yaml) | Archived arm (retired 2026-12-21 in batch `retire-abac56e6a401`): the failed SGLang route for Qwen3.8-Flash-Next, score 44.2, verdict failed. |
| [`qwen3.8-flash-next-uncensored-nvfp4-vllm.yaml`](../../attic/cybersec/qwen3.8-flash-next-uncensored-nvfp4-vllm.yaml) | Archived arm (retired 2026-12-21 under recipe conservation, ranked list from `tools/retire-select.py --base bcf203aa`): the failed vLLM sibling route for Qwen3.8-Flash-Next, ranked #12 (score 44.2, verdict failed). Its failure detail stays in git history and the receipt cited in its manifest row. |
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

## Footnotes from root README

_These footnotes were moved here from the root [README.md](../../README.md) to keep the main index concise. They document arm-specific measurement provenance._

* _The AEON row's **C1 33.3** is its earlier single-point figure — **C2/C5/C10 are the 2026-10-17 ladder** (`bench_3ee8fda63ada`), the lane's first._
* _The uncensored-27B row's **C1 10.2** is its earlier decode-triage C1 (`bench_edd91a07aee4`); **C2/C5/C10 are the 2026-10-18 ladder** (`bench_4c30a992c771`, receipt `~/benchmarks/ladders-solo-20261018/`), same-boot C1 9.75 — 4.4 % below the triage figure, outside that cell's ±0.24 but one boot. It climbs to c10 because 358,261 fp8 KV tokens carry ten concurrent 2048/128 requests with no queueing._
* _The **NEXTN** row is the plain arm's checkpoint with SGLang spec decode on its own BF16 MTP head — one boot 2026-10-18, `~/benchmarks/cybersec-nextn-20261018/` (`cells.json` decode rows, `bench_cab845506821`). Its control is the same recipe without the speculative block (`bench_edd91a07aee4` / the 2026-10-14 arm-1 triage), so C1 is cross-boot; accept len 2.774 at c=1 (n=39 decode-batch lines, min 1.80). The one capability cost is the scheduler budget: `max_total_num_tokens` 167,985, i.e. the served context is **below** the advertised 262,144 — attributed to the draft pool only **unverified**, because the control's boot log was not retained. For scale, the DFlash2 sibling's ceiling is 30.2–33.8 t/s, so this arm reaches ~44–49 % of it on a different body._

**13G pin bump, verified 2026-12-14 (instrumented-vs-instrumented ABBA pair on `.35`, single node, 2 legs per cell).** Baseline receipt `rcpt-52b64d39a7ee` pins `1af1635a…`; head receipt `rcpt-024e0b076fc1` pins `ca34079a…`; both boot the same image (`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-a37cc46-cu130@sha256:ef2d4bc8…`), 4/4 legs healthy, `oom_verdict: clean`, ttr 24.3 s on the head leg. Decode C1/C2/C5/C10: **27.25 / 43.61 / 50.31 / 42.60 t/s** head vs **26.84 / 43.57 / 49.82 / 42.79 t/s** baseline — max delta 1.5 %, inside the 5 % pair tolerance; the C5/C10 lift over the shipped row is instrumentation, not a pin-bump gain. Quality identical: contract, BFCL, hard and needle 1.0, house 0.5 on the same two hard misses (`house_hard_reverse`, `house_hard_mod`) on both sides; head axes fall inside the paired-baseline bands. The previously 401-blocked head comparison is closed as a no-op re-pin. The row keeps the uninstrumented 2026-10-24 ladder; these instrumented figures are comparable only with this instrumented baseline, never with that ladder or other uninstrumented rows.

**15.7G DFlash2 pin bump, verified 2026-12-14 (instrumented-vs-instrumented ABBA pair on `.35`, single node, 2 legs per cell).** Baseline receipt `rcpt-a2cde8ddce23` pins `1af1635a…`; head receipt `rcpt-9c503f511b6d` pins `ca34079a…`; both boot the same image (`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-a37cc46-cu130@sha256:ef2d4bc8…`), 4/4 legs healthy (`a1`/`b1`/`b2`/`a2`), `oom_verdict: clean`, ttr 35.6 s on the head leg. Decode C1/C2/C5/C10: **27.85 / 38.82 / 43.46 / 33.72 t/s** head vs **28.52 / 39.77 / 43.23 / 33.94 t/s** baseline — max delta 2.4 %, inside the 5 % pair tolerance. Quality identical: contract, BFCL and needle 1.0, hard and house 0.5 on the same misses (`gsm8k_1`, `house_hard_reverse`, `house_hard_mod`) on both sides; head axes fall inside the paired-baseline bands. The previously 401-blocked head comparison is closed as a no-op re-pin. The row keeps the 2026-11-21 ladder; the pair itself moved ≤ 2.4 %, so the C5/C10 lift over that row (35.6 → 43.5 and 31.0 → 33.7 t/s) is a boot/measurement-shape difference, not a pin-bump gain.

**NEXTN pin bump, verified 2026-12-15 (instrumented-vs-instrumented ABBA pair, single node, 2 legs per cell).** Baseline receipt `rcpt-6879719c1f12` pins `d350e02d…`; head receipts `rcpt-333ac2c75087` and `rcpt-7ec79b3fdd7e` pin `94643e8c…`. Both boot the same image (`@sha256:1f2a1a57…`), both report `oom_verdict: clean`, and both are quality-identical to their paired baseline on every axis (bfcl 1.0, contract 1.0, needle 1.0, hard 0.5, house 0.5; 0 refusals, 0 errors, 0 truncations); boot-to-ready 338 s and 326 s. Decode parity holds: head C1 14.55 / 14.80 vs baseline 15.20 t/s (−3.4 %, inside the pair's 5 % tolerance), with the head ladder at C2 29.56 · C5 62.88 · C10 108.22 t/s against the baseline's 30.00 / 65.54 / 98.89. The row keeps its earlier C1 14.72 and dash cells because those figures predate instrumentation; the instrumented ladder above is comparable only with other instrumented boots of this recipe.

**Foundation-Sec-1.1-8B-Instruct Q4_K_M provenance (instrumented, single Spark, TP=1).** Receipt `rcpt-6a492f83f68e` (`run-cdf969e21a96`): healthy boot, `oom_verdict: clean`, TTR 23.7 s, two-pass `preheat_v1` methodology, warm C1/C2/C5/C10 **41.37 / 70.31 / 107.88 / 123.21 t/s** (n=5, d0, pp 2048, tg 128; prefill 3,200.9 → 2,719.9 t/s). Quality on the same instrumented harness: contract 1.0, hard 1.0, needle 1.0 (2k and 8k), house 0.75 (misses `house_hard_reverse`), **BFCL 0.0** (0/2: answers tool prompts conversationally instead of emitting calls). Instrumented figures compare only with other instrumented boots of this recipe, never with pre-2026-11-08 baselines. The upstream repo is gated with `license_status: unknown` (`📜`): each node needs an `HF_TOKEN` with the release accepted; no weights are redistributed.
