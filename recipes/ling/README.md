# Ling lane

Recipes for the **Ling** family from inclusionAI on NVIDIA DGX Spark (GB10, sm_121): the
one-node **Ling-3.0-flash-int4** accuracy leader and the four-node **LingSante-3.1-flash-MXFP4**
arm. The lane was split out of [`recipes/explore/`](../explore/) on 2026-12-15; the 2026-12-01
checkpoint census (`ling` lane call) is folded into this README.

## Contents

- [Arms](#arms)
- [Ling-3.0-flash-int4-dspark-sglang](#ling-30-flash-int4-dspark-sglang)
- [LingSante-3.1-flash-MXFP4](#lingsante-31-flash-mxfp4)
- [Ling-3.2-air (2026-12-01 checkpoint census)](#ling-32-air-2026-12-01-checkpoint-census)
- [Footnotes from root README](#footnotes-from-root-readme)

## Arms

| Recipe | Engine | Nodes | Status | Size / memory | Flags | Model Cards |
|---|---|---|---|---|---|---|
| `ling-3.0-flash-int4-dspark-sglang.yaml` | SGLang | 1 (TP=1) | measured 2026-10-18, kept — accuracy leader (2026-10-19) | ~77 GB INT4 + 2.7 GB draft; util 0.80; 154 GB distributed | 🧠 | [Model][inclusionAI/Ling-3.0-flash-int4] [Draft][inclusionAI/Ling-3.0-flash-dspark] |
| `lingsante-3.1-flash-mxfp4-tp4-sglang-nograph.yaml` | SGLang | 4 (TP4/EP4) | boot-verified READY 2026-12-02; first request dies on the Humming row-buffer check | 291.72 GiB MXFP4/FP8; ~73 GiB/rank; util 0.85 | — | [Model][inclusionAI/LingSante-3.1-flash-MXFP4] |

Flags are defined in [Recipe Flags](../../README.md#recipe-flags); 🧠 marks a thinking channel,
not a capability battery that passed. The shipped LingSante arm is the eager-decode fallback;
the primary `lingsante-3.1-flash-mxfp4-tp4-sglang.yaml` recipe is archived in
[`attic/explore/`](../../attic/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml) and the two
retired diagnostic variants in [`attic/ling/`](../../attic/ling/ARMS-MANIFEST.md) (frozen
provenance). Build inputs for the lane are [`Dockerfile.lingsante-sglang`](Dockerfile.lingsante-sglang)
and [`Dockerfile.ling3-torchcodec`](Dockerfile.ling3-torchcodec).

## [ling-3.0-flash-int4-dspark-sglang](ling-3.0-flash-int4-dspark-sglang.yaml)

SGLang · **1 node (TP=1)** · **kept — accuracy leader (2026-10-19)**.

- **Model:** `inclusionAI/Ling-3.0-flash-int4` (MIT) + the DSpark draft `inclusionAI/Ling-3.0-flash-dspark`
  (pinned `d60b0e12…`).
- **Size / memory:** ~77 GB INT4 weights (+ 2.7 GB draft); 154 GB distributed (`model_file_selection: all`
  is required — the 17.59 MiB safetensors index exceeds the 16 MiB inventory cap).
- **Flags / non-obvious knobs:** `mem-fraction-static: 0.80` (KV pool 313,248 tokens on the
  2026-10-18 ladder boot; 313,752 on the 2026-10-12 boot — same util, inter-boot spread; 0.87 stays
  the documented OOM-risk ceiling); `served_model_name: inclusionAI/Ling-3.0-flash-int4` declared *and*
  rendered (sparkrun otherwise rewrites `{model}` to the snapshot path); the draft pin is rendered as
  `--speculative-draft-model-revision {speculative_draft_model_revision}` (not distribution-only). KDA
  ReplaySSM verify path.
- **Serving note:** the official LMSYS `sglang:dev-Ling-3.0-flash` image runs the arm — the
  third-party Spark port's GHCR image predates the `dspark_components` /
  `--enable-linear-replayssm-spec` flags this recipe needs (digest-pinned).
- **Measured:** ladder @ d0, pp 2048 / tg 128, n=5 — **C1 49.7 ± 6.0 · C2 66.2 ± 7.1 · C5 100.2 ±
  6.4 · C10 85.9 ± 3.1 t/s** (`bench_7c46291e9bbb`); the aggregate peaks at c5 and dips at c10, one
  window with no same-window control, so a plateau reading rather than a knee. The earlier boot's
  single points stand as history: C1 **45.5 t/s** (σ 5.5) / 32.3 @ d8k. Quality on the ladder's boot:
  contract ok; house **37/37**; arc **94.5 %** / gsm8k **94.0 %** (n=200 each); bfcl **88.0 %**
  (1091/1240); needle **3/3 @32k · 3/3 @131k · 2/3 @262k**. The 262k cell and its mechanisms: the
  suite's 900 s per-request cap (a 256k prefill plus reply measures 1,333–1,360 s) timed all three
  out, re-probing at needle-haystack's 64-token default cut all three at `finish_reason=length`
  (1/3), and at 512 tokens 2/3 retrieve — the remaining miss genuine: depth 90 returned
  `79不1-ALBATROSS` for `7901-ALBATROSS` in 96 tokens at `finish_reason` stop. **This supersedes the
  earlier "262k needle PASS".** Receipts `~/benchmarks/ladders-solo-20261018/` (`ling-suite/`,
  `ling-needle-262k-mt512/`).
- **Second ladder (2026-10-26, spares-lane, `.35`, pool-era route):** C1 **42.0 ± 3.3 · C2 65.3 ± 6.5 · C5 104.9 ± 4.8 · C10 86.9 ± 4.1 t/s** (`~/benchmarks/spares-20261026/ling-ladder/RECEIPT.md`, 5 runs) — reproduces the 2026-10-18 row (49.7/66.2/100.2/85.9) inside the 7-25 % inter-boot floor, same peak-at-c5 shape. Two tooling notes this boot proved: the arm needs **~13 min to ready** on a first pool read (24 shards at ~25 s/shard), which is past the benchmark runner's readiness give-up — the harness tears the boot down mid-load and the cell must be measured with the runner's own tool manually (`uvx llama-benchy --base-url http://<node>:8030/v1 … --extra-body return_token_ids=false`, the sglang streaming suppression the runner otherwise applies itself; the base URL must carry `/v1` or the warmup 404s). A `readiness:` block in the recipe would re-enable harness-driven ladders.
- **Campaign ladder (2026-11-03, tp12, `.30`):** C1 **47.30 ± 7.26** · C2 **67.73 ± 9.54** · C5
  **109.70 ± 4.40** · C10 **89.82 ± 2.95 t/s** @ d0, pp 2048 / tg 128, n=5 — reproduces the
  2026-10-18 row (49.7 / 66.2 / 100.2 / 85.9) inside the inter-boot floor and keeps its
  peak-at-c5, dip-at-c10 shape; standard suite **97**/100 (15/15, `tool-eval-bench` 2.6.0;
  deployability 89, responsiveness 69). Receipt
  `~/benchmarks/tp12-20261103/ling-3.0-flash-int4-dspark-sglang/` (`ladder.json`, `house.json`).
- **License:** MIT.

## LingSante-3.1-flash-MXFP4

The checkpoint is ~560B total / ~25B active, a KDA-linear plus MLA MoE hybrid (72 layers, hidden
4,096, 512 experts top-8, 262,144 context, one retained MTP layer) in MXFP4/FP8 (291.72 GiB),
served TP4/EP4 across four DGX Sparks (MIT). The recipe and image are pinned to
`inclusionAI/LingSante-3.1-flash-MXFP4` revision `fc5a626c…`; the image
[`Dockerfile.lingsante-sglang`](Dockerfile.lingsante-sglang) republishes the day-0
`lmsysorg/sglang:dev-Ling-3.0-flash-VL` build (`inclusionAI` `ling3flash-vl-code` `20753cb4e`) and
asserts `bailing_hybrid`, the Humming runner and the `ling3` parsers at build time.

The card's launch line fails on Humming's row-buffer shape check: `32 != 448` in decode graph
capture and `32 != 48` in eager on a 6-token prompt — both shapes are 8 × 4 rows. Receipt
`~/benchmarks/lingsante-graph-20261202/`. The shipped arm,
[`lingsante-3.1-flash-mxfp4-tp4-sglang-nograph.yaml`](lingsante-3.1-flash-mxfp4-tp4-sglang-nograph.yaml),
keeps NEXTN and runs decode eager (`--cuda-graph-backend-decode disabled`); it reaches READY in
927 s and answers `/v1/models` 200, but the first chat request dies in eager on the same
`32 != 48` check. Engine support, the Humming kernels on sm121 and every rate remain unverified.

Two diagnostic siblings are retired in [`attic/ling/`](../../attic/ling/ARMS-MANIFEST.md):

- [`lingsante-3.1-flash-mxfp4-tp4-sglang-nospec.yaml`](../../attic/ling/lingsante-3.1-flash-mxfp4-tp4-sglang-nospec.yaml)
  omitted `--speculative-algorithm` and kept decode graphs on. Booted 2026-12-16 on `.31`–`.34`
  (task `0333ef808ddac471_c53dcafc7f95`): weights loaded in 645 s, then decode graph capture
  failed `32 != 232` (`num_tokens_per_req=1`, bs up to 29) — the same 8 × 4 row buffer, so
  speculative decode is not the cause. Receipt `~/benchmarks/lingsante-graph-20261202/nospec/`.
- [`lingsante-3.1-flash-mxfp4-tp4-w4a16-sglang.yaml`](../../attic/ling/lingsante-3.1-flash-mxfp4-tp4-w4a16-sglang.yaml)
  leaves `SGLANG_HUMMING_INPUT_QUANT_CONFIG` unset so the Humming expert path takes BF16 (W4A16)
  activations. It is authored and unmeasured — no boot receipt.

The primary recipe remains frozen in
[`attic/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`](../../attic/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml).

*2026-12-01 checkpoint census:* config reports 294,289,983,808 stored params — 277,830,696,960 I8
values that unpack two MXFP4 weights each, so the card's ~560B total / ~25B active is right (72
layers, hidden 4,096, 512 experts top-8, 262,144 context, KDA linear attention plus MLA); repo
313,231,877,012 B, MIT, ungated (VERIFIED, config/card/tree). The card's launch line needs SGLang
with the `humming` MoE runner and Humming 0.1.12; SGLang `main` carries `configs/bailing_hybrid.py`
and `layers/moe/moe_runner/humming.py` but no published image named that build, and vLLM registers
`bailing_hybrid` only in speculative/arch-conversion paths (VERIFIED, code search). Fit: 291.72 GiB
across TP4/EP4 is 72.9 GiB per node, leaving about 37 GiB per node (roughly 150 GiB total) for KV at
262,144 context. Lane **ling** (proposed for candidates 5 and 7). Verdict: **needs a build** — an
SGLang-main image carrying Humming, then a TP4 boot (frozen queue row
`ling-lingsante-3.1-flash-mxfp4`; sm121 behavior not verified).

## Ling-3.2-air (2026-12-01 checkpoint census)

Lane **ling** candidate; the frozen TP4 recipe is
[`attic/explore/ling-3.2-air-tp4-sglang.yaml`](../../attic/explore/ling-3.2-air-tp4-sglang.yaml)
(no boot ran in the census).

- Hybrid-linear MoE VL: 124B total / 5.5B active, 2 dense layers, 262,144 context,
  `bailing_moe_v3_vl`, `BailingMoeV3VLForConditionalGeneration`. Repo 129,299,950,046 B FP8
  (126,609,211,392 E4M3). MIT. **VERIFIED.**
- **Engine**: the card's day-0 image `lmsysorg/sglang:dev-Ling-3.0-flash-VL` exists and publishes an
  arm64 manifest, with a TP4 launch, NEXTN MTP, and `ling3` parsers; vLLM `main` also lists the
  architecture. **VERIFIED** (Docker Hub manifest, vLLM roster).
- **Fit**: 120.42 GiB across TP4 is 30.1 GiB per node, leaving roughly 80 GiB per node for KV —
  comfortable; the card's own recipe is TP4. TP2 is plausible (60.2 GiB per node, roughly 50 GiB
  left) but unproven on GB10.
- **Verdict: arm now** — clone the card's TP4 recipe onto the day-0 image (frozen queue row
  `ling-3.2-air-tp4`).

## Footnotes from root README

* _The **ling** row's C2/C5/C10 are the 2026-10-18 ladder @ d0 pp2048 tg128 n=5, decode rows only (`bench_7c46291e9bbb`, `~/benchmarks/ladders-solo-20261018/`), whose same-boot C1 is 49.7 ± 6.0 — inside the C1 σ the row quotes. Ling's 262k needle cell is 2/3: two instrument artifacts (the suite's 900 s per-request cap, needle-haystack's 64-token default) plus one genuine depth-90 miss, so it supersedes the earlier 262k PASS._
* _The **LingSante-3.1-flash-MXFP4** arm is boot-verified to READY (2026-12-02) but its first request dies on the Humming row-buffer check (`32 != 48`), so no rate is claimed; the retired nospec and w4a16 variants live in [`attic/ling/`](../../attic/ling/ARMS-MANIFEST.md) and the primary in [`attic/explore/`](../../attic/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml)._

<!-- Links -->
[inclusionAI/Ling-3.0-flash-int4]: https://huggingface.co/inclusionAI/Ling-3.0-flash-int4
[inclusionAI/Ling-3.0-flash-dspark]: https://huggingface.co/inclusionAI/Ling-3.0-flash-dspark
[inclusionAI/LingSante-3.1-flash-MXFP4]: https://huggingface.co/inclusionAI/LingSante-3.1-flash-MXFP4
