# `attic/explore/` — archived Explore-lane recipes

**What this is.** Every Explore recipe that is **not in the lane's 2026-10-19 Pareto set**, plus the
lane's earlier archives. Everything here is **tracked** (so it is never lost) because a `bench_*` id
is the provenance of a result and the recipe file is the convenience for reading what that id ran.
`recipes/explore/` is a shipped artifact (distributed over git to nodes and third parties); a
measured-but-not-selected arm or a closed-question variant there is clutter and a hazard to the next
reader, who cannot tell a live recipe from a dead one. See `attic/qwen4/ARMS-MANIFEST.md` for the same
policy stated at length.

## Contents

- [Selection 2026-10-19 (owner directive)](#selection-2026-10-19-owner-directive)
- [Why these and not the rest](#why-these-and-not-the-rest)
- [Unmeasured tiers — recorded, no file to move](#unmeasured-tiers--recorded-no-file-to-move)
- [Selection history (2026-10-13)](#selection-history-2026-10-13)
- [Manifest](#manifest)
- [Archived mods and build files](#archived-mods-and-build-files)
- [Probes](#probes)

## Selection 2026-10-19 (owner directive)

**Top candidates are optimized for generation speed, concurrency, accuracy and small size; the rest
moves here.** Ties break on the owner's 2026-10-11 weighting: **node count (lower) → accuracy
(higher) → speed (higher) → memory (lower)**. Every measured arm in this lane is 1 node, so node
count tied and the other three axes decided.

The shipped set after this pass — 5 measured arms plus 1 authored-unbooted arm:

| arm | axis it owns | C1 t/s | concurrency | accuracy (house / hard cells) | size |
|---|---|---|---|---|---|
| `ling-3.0-flash-int4-dspark-sglang` | **accuracy leader** | 49.7 | 100.2 @ c5, 85.9 @ c10; KV 1.20× at 262k, 6 seqs | 37/37 · ARC 94.5 · GSM8K 94.0 · BFCL 88.0 · needle 3/3/3/2 | 77 GB + 2.7 GB draft |
| `kolibri-1-apex-24bpw-llamacpp` | **smallest 262k with measured headroom** | 63.24 | 113.4 @ c2, 78.6 @ c10; 4 slots | 37/37 · no hard cells | 22.7 GiB, **79 GiB available** while serving 262k |
| `poolside-laguna-xs-2.1-nvfp4-dflash-vllm` | **best 262k aggregate at c10** | 55.3 | 141.3 @ c10, still rising; KV 5.59× at 262k, 8 seqs | 35/37 · ARC 66.0 · GSM8K 90.5 · BFCL 60.1 · TEB 97 · needle 2/2/3 | 21.6 GB + 0.92 GB draft |
| `mellum2.1-12b-a2.5b-q4km-thinking-llamacpp` | **fastest decode + best aggregate peak + smallest weights** | 111.9 | 208.0 @ c5, 146.4 @ c10; 8 slots | 37/37 · ARC 77.0 · GSM8K 93.5 · BFCL 88.3 · TEB 97 · needle 3/3 @131k | **8.07 GB** |
| `qwen-image-2.1-turbo-7b-bf16-diffusers-script` | **media-gen, cells closed** | 0.088 img/s (11.33–11.41 s @1024²; 53.24 s @2048²) | one request at a time | n/a (non-commercial eval arm) | 32.5 GB; peak 59.78 GiB @2048² |
| `poolside-laguna-m1-nvfp4-vllm-tp2` | authored, **unbooted** — stays | — | — | — | 139.3 GB / 2 nodes |

> **2026-10-22 correction — the history above is kept as written.** The
> `poolside-laguna-m1-nvfp4-vllm-tp2` row says "authored, **unbooted**", which was true on
> 2026-10-19 and false from **2026-10-20**, when the arm booted on a test pair: `/v1/models` 200
> ≈43 min after launch, then a decode ladder and the standard suite (both in
> [`recipes/explore/README.md` §Laguna-M.1](../../recipes/explore/README.md#poolside-laguna-m1-nvfp4-vllm-tp2)).
> On 2026-10-22 its `container:` pin moved to `vllm/vllm-openai:v0.32.0` for the CVE reason **without**
> a re-boot, so every number quoted for this arm remains a `v0.29.0` measurement.

The full 14-row decision table, with one receipt path per row, is
[`recipes/explore/README.md` §Selection](../../recipes/explore/README.md#selection-2026-10-19).

## Why these and not the rest

- **Kolibri-1 FP8 was the 2026-10-13 rank-2 pick** (37/37 union, 47.2 t/s, 74 GB). Its own 4-bit
  re-packs cut the weights to ~42.6 GiB, lift C1 to 52.4 and c10 to 105.6 at the same 4-slot cap and
  the same house score, and Ling carries the deeper accuracy evidence (ARC/GSM8K/BFCL). The FP8 base
  leads no axis. The best pack (`iSkye/Kolibri-1-NVFP4-Experts`) then loses the tie to the APEX-24bpw
  tier: equal house accuracy (37/37, a saturated battery), **63.8 vs 52.4 t/s** and **22.7 vs 42.6 GiB**.
  The other two packs are 36/37 (budget artifact) and a failed strict-KL screen respectively.
- **The other Mellum arm is the Q4_K_M GGUF's parent.** Same checkpoint, same 131,072 window:
  the GGUF is 111.9 vs 42.3 t/s, 208.0 vs 135.6 aggregate, 8.07 vs 24.3 GB, and carries the
  ARC/GSM8K/BFCL/TEB cells the BF16 arm never measured.
- **Laguna-S is dominated by Laguna-XS** on every axis that is comparable: house 35 vs 33 (of 37),
  C1 55.3 vs 20.3, 21.6 GB vs 95.61 GiB resident, 262,144 vs 98,304 window — and the S draft declares
  no license.
- **Mistral-Small-4 is measured-rejected, not merely unselected:** the authored 262,144 window does not
  boot (72.0 GiB KV needed, 24.51 GiB available), the servable ceiling is **89,216 tokens at 1.01×
  concurrency**, and C1 **28.94** is below every keeper. Its 33/37 default / 36/37 thinking ceiling is
  matched by smaller arms.
- **Humanizer is off-brief** (no reasoning or tool-calling), the slowest measured arm (7.6 t/s), and
  serves only `/v1/completions` — no ladder, no house/needle/ARC/GSM8K/BFCL/TEB cell, so it cannot be
  scored on any of the four axes.

## Unmeasured tiers — recorded, no file to move

The three unrun Kolibri GGUF tiers named by the 2026-10-19 directive — `Hob-forge/Kolibri-1-GGUF`
(`Q2_K … Q8_0`), `webmp3/Sakura-MicroQuality-*` (`IQ4_XS` / `IQ3_XXS` / `IQ2_XS`) and
`aparusel/ds4-kolibri-1-gguf` (plus kirill's MXFP4-GGUF) — were **never authored as recipes**: no such
YAML exists in the tree, so there is nothing to archive. They are classified **unmeasured / not
built**, and cannot win on measurement without a boot. The measured tier ladder already answers their
question in the direction that matters: APEX-2.4bpw (22.70 GiB) beats the 44.98 GiB Q4_K on size **and**
every ladder cell, and the house battery saturates 37/37 for both, so a further tier would have to
produce hard-cell evidence (ARC/GSM8K/BFCL), not another 37/37.

## Selection history (2026-10-13)

The first pass kept two arms under the owner's accuracy-first criterion:

| rank | arm | accuracy | memory | C1 t/s | outcome |
|---|---|---|---|---|---|
| 1 | `ling-3.0-flash-int4-dspark-sglang` | **37/37** | 154 GB | 45.5 | **KEPT** — accuracy champion (still kept 2026-10-19) |
| 2 | `kolibri-1-78b-fp8-vllm` | 36/37 (**37/37 union** — the lone miss is a thinking-budget truncation) | 74 GB | 47.3 | kept then; archived 2026-10-19 (its 4-bit re-packs and Ling supersede it) |
| 3 | `nemotron-3.5-lightning-30b-nvfp4-dspark-vllm` | 33/37 | 21 GB | 77.7 | archived — fastest then, but the lane's **lowest accuracy** |
| — | `nemotron-3.5-lightning-30b-nvfp4-dspark-1m-vllm` | 33/37 | 21 GB / 0.91 | 72.2 | archived — a variant of the 262k recipe; its question (the card's 1M claim) is closed |

**Added 2026-10-18 — `nemotron-3-super-120b-a12b-nvfp4-vllm`.** Trial complete, no lane slot. It ranks
below `mistral-small-4-119b-nvfp4-vllm` (itself rejected at 28.9 t/s C1): 15.9 t/s against 28.9 at
equal-or-better accuracy (house 37/37). Full numbers, the params correction and the two boot defects are
in its manifest row below.

## Manifest

| file | runtime | one-line delta | why archived | where its facts now live |
|---|---|---|---|---|
| `kolibri-1-78b-fp8-vllm.yaml` | vLLM 0.29 + plugin | the 2026-10-13 rank-2 pick; 74 GB FP8; C1 **47.2 ± 0.1**, ladder 47.2 / 76.2 / 77.6 / 83.5; KV 1,859,922 tok; house 37/37 | **No axis lead.** Its own 4-bit packs are 42.6 GiB at 52.4 t/s / 105.6 c10 / 37/37, and Ling carries the deeper accuracy evidence (ARC 94.5 / GSM8K 94.0 / BFCL 88.0). Not fastest, not best aggregate, not smallest, not accuracy leader. | Ladder `~/benchmarks/ladders-solo-20261018/kolibri-ladder.json`, battery `kolibri-battery-8192.json`; history in [`AGENTS.md`](AGENTS.md) §Kolibri-1. |
| `kolibri-1-apex-q4k-llamacpp.yaml` | llama.cpp (fork) | uniform 4.50 bpw; C1 **57.67 ± 0.21**; ladder 56.16 / 90.23 / 83.25 / 67.50; 41.89 GiB; house 37/37 | The 2.4bpw tier wins both measurable axes (−8.8 % d0, −11.3 % d8192, −20/−15/−14 % at c2/c5/c10 for nearly double the weight bytes). Q4_K's only claimed edge is the uploader's KLD figure, which the house battery cannot see — 37/37 has **zero ranking power**. | `~/benchmarks/kolibri-gguf-20261018/q4k/` (`q4k-ladder.json`, `q4k-triage.json`, `q4k-battery.json`). |
| `kolibri-1-apex-24bpw-llamacpp.yaml` | llama.cpp (fork `kolibri1`) | kept 2026-10-19 as the smallest 262k arm with measured headroom: 22.70 GiB, C1 **63.24 ± 0.50**, ladder 63.83 / 113.35 / 98.30 / 78.62; house 37/37; needle 3/3 @32k/131k/262k | **Ranked conservation retirement 2026-12-22** (#1 at base `13a01806`, score 49.5; paired with the two `recipes/mistral/` NemoChonk Nano arms). The recipe is frozen provenance. | Lane §[kolibri-1-apex-24bpw-llamacpp](../../recipes/explore/README.md#kolibri-1-apex-24bpw-llamacpp); receipts `~/benchmarks/kolibri-gguf-20261018/`, `~/benchmarks/kolibri-apex-suite-20261020/`, `~/benchmarks/spares-20261026/`. |
| `mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml` | vLLM nightly (NVFP4) | TP=2 NVIDIA `MiMo-V2.6-Flash-RL-NVFP4` trial (309B total / 15B active; text-only 131,072-token cell) | **Ranked conservation retirement 2026-12-22** (#2 at base `13a01806`, score 49.3; paired with the two `recipes/mistral/` NemoChonk Nano arms). No serving ladder or quality receipt: boots marked healthy while every prompt looped `lock` (zero-attention diffkv dispatch, `rcpt-93ca985f7032`). | Lane §[MiMo-V2.6-Flash](../../recipes/explore/README.md#mimo-v26-flash--retired-2026-12-22); [`MIMO-NVFP4-QKV-DIAGNOSIS.md`](MIMO-NVFP4-QKV-DIAGNOSIS.md). |
| `twil-8b-bf16-reasoning-sglang.yaml` | SGLang `v1.0.0-cu130` | eval-only 8.79B Granite-4.2 derivative; authored 2026-11-16, booted 2026-12-01 (chat PASS), no throughput or quality cell | **Ranked conservation retirement 2026-12-22** (#1 at base `62b34484`, score 43.6; paired with the two `recipes/muse/` Muse-Glimmer 1.5 arms). Eval-only non-commercial license; boot-verified only, never measured. | Lane §[twil-8b-bf16-reasoning-sglang](../../recipes/explore/README.md#twil-8b-bf16-reasoning-sglang); boot PASS in [`PIN-CVE-AUDIT-20261201.md`](../../mad-science/PIN-CVE-AUDIT-20261201.md). |
| `nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml` | vLLM 0.32 nightly | kept 2026-10-21 as fastest single-node C1 at the smallest footprint: 20.10 GiB, `max_model_len` 32,768; C1 **63.27 ± 0.65**, ladder 63.27 / 90.81 / 122.27 / 144.15; house **37/37** @2048 | **Ranked conservation retirement 2026-12-22** (#2 at base `62b34484`, score 43.5; paired with the two `recipes/muse/` Muse-Glimmer 1.5 arms). Frozen provenance; measurements remain valid. | Lane §[nemotron-3.5-lightning-30b-a3b-nvfp4-vllm](../../recipes/explore/README.md#nemotron-35-lightning-30b-a3b-nvfp4-vllm); receipts `~/benchmarks/reasoning-candidates-20261021/`, `~/benchmarks/tp12-20261103/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm/`. |
| `kolibri-1-78b-fp8-tensorfold-drafter-sglang.yaml` | SGLang shim + TensorFold fork | C1 **55.6 ± 5.9** (d8192 54.6) at acceptance 1.91; house 37/37; 4 streams @ 262,144 | +18 % C1 over FP8, but **no ladder** (aggregate unmeasured), a 4-slot cap, and it loses the tie to APEX-24bpw (63.8 C1, 22.7 GiB) and to the packs (105.6 c10 at the same cap). The fork also needs one successful completion before it is benchable — a fresh boot can serve 500s behind a ready port. | `~/benchmarks/kolibri-mtp-20261018/mtp-triage.json` + `house/summary.json` + `REPORT.md`. |
| `kolibri-1-nvfp4a16-fp8-vllm.yaml` | vLLM 0.29 + plugin | 42.69 GiB NVFP4-A16; C1 **52.48 ± 0.21**; ladder 52.11 / 91.64 / 95.15 / 106.39; KV 4,606,739 tok; house **36/37** | Loses the accuracy tie to iSkye's 37/37 (its miss is a needle-budget artifact, but the other pack does not have one), same speed class as the other two packs, no axis lead. | `~/benchmarks/kolibri-quants-20261018/quantinine/` (`c2c5c10-ladder.json`, `triage.json`, `battery.json`). |
| `kolibri-1-nvfp4-experts-vllm.yaml` | vLLM 0.29 + plugin | 42.6 GiB; C1 **52.37 ± 0.05**; ladder 52.00 / 91.58 / 95.03 / 105.58; KV 4,618,726 tok; house 37/37 | The best of the three packs, but the tie-break decides against it: **APEX-24bpw is faster (63.8 vs 52.4) and smaller (22.7 vs 42.6 GiB) at equal house accuracy**, and Laguna-XS owns high-concurrency 262k with 10 real in-flight requests. The card's 265.9 t/s at c8 does not reproduce (198.6 at 8 slots, 136.1 at the shipped 4). | `~/benchmarks/kolibri-quants-20261018/iskye/` (`c2c5c10-ladder.json`, `triage.json`, `battery-4096.json`). |
| `kolibri-1-mxfp4-mxwave-vllm.yaml` | vLLM 0.29 + plugin (`--moe-backend marlin`) | 40.93 GiB; C1 **51.60 ± 0.16**; ladder 51.41 / 92.64 / 96.28 / 108.20; house 37/37 | **Failed its own strict KL screen** — 0.0551 nats against a 0.030 threshold (PPL +1.53 %, German +2.20 %, code +3.24 %), so its 37/37 is not quality parity. No axis lead. | `~/benchmarks/kolibri-quants-20261018/kirill/` (`perf-ladder.json`, `decode-triage.json`, `quality-battery.json`). |
| `poolside-laguna-s-2.1-nvfp4-dflash-vllm.yaml` | vLLM 0.29 | 95.61 GiB resident; 98,304 window; C1 **20.26 ± 0.87**; ladder 20.26 / 29.26 / 38.96 / 53.80; house 33/37 | **Dominated by Laguna-XS on every axis**: accuracy 35 vs 33 (of 37), C1 55.3 vs 20.3, 21.6 GB vs 95.61 GiB, 262,144 vs 98,304 window. The shipped S draft also declares no license. | `~/benchmarks/sweep2-20261018/laguna-s-ladder.json` + `laguna-s-suite/summary.md`. |
| `humanizer-12b-vllm.yaml` | vLLM 0.30 | `/v1/completions` text rewriter; 7.6 t/s; 0 fact losses across 40 rewrites (1 genuine defect outside the instrument); 88 GB repo on disk | **Off-brief**: no reasoning or tool-calling. Slowest measured arm, and the checkpoint ships **no chat template at all** — vLLM's `/v1/chat/completions` 400s on it (a property of the checkpoint, not an engine fault), so the chat route exists for no arm here ⇒ **no ladder** and no house/needle/ARC/GSM8K/BFCL/TEB cell; it cannot be scored on any of the four axes. | `~/benchmarks/humanizer-20261014/results.json` + `SUMMARY.md`. |
| `mellum2.1-12b-a2.5b-bf16-thinking-vllm.yaml` | vLLM 0.29 | 24.3 GB; C1 **42.3 ± 0.1**; ladder 42.3 / 67.2 / 99.9 / 135.6; house 36/37 | **Dominated by its own Q4_K_M sibling** (same checkpoint and 131,072 window): 111.9 vs 42.3 t/s, 208.0 vs 135.6 aggregate, 8.07 vs 24.3 GB, 37/37 and the ARC/GSM8K/BFCL/TEB cells this arm never measured. | `~/benchmarks/mellum-20261015/perf-ladder.json` + `house.json`; [`MELLUM-21.md`](MELLUM-21.md). |
| `mistral-small-4-119b-nvfp4-vllm.yaml` | vLLM 0.29 (`VLLM_MLA_DISABLE=1`) | 66.06 GiB weights; **89,216-token** servable ceiling; C1 **28.94 ± 0.03**; ladder 28.94 / 43.00 / 61.00 / 75.57; house 33/37 default, 36/37 ceiling | **Measured-rejected.** The 262,144 window it carried at measurement does not boot (72.0 GiB KV needed vs 24.51 GiB available); at the ceiling one full-window request takes the whole pool (**1.01×**); C1 is 42 % below Ling (49.7) and 74 % below the fastest arm (111.9); its 36/37 thinking ceiling is matched by smaller arms. | `~/benchmarks/mistral-119b-20261018/REPORT.md`, `c1-decode-triage.json`, `ladder-d0.json`, `suite/summary.md`. |
| `nemotron-3.5-lightning-30b-nvfp4-dspark-vllm.yaml` | vLLM | the lane's original shipped default; 77.7 t/s @ d0; 21 GB / 0.80 | **Lowest accuracy (33/37, identical miss set reproduced 2026-10-13)** — it pays ~4 quality tasks for its speed. | [`AGENTS.md`](AGENTS.md) §"Measured" (the Nemotron bullets); receipts `~/benchmarks/explore-tp1-20261013/`. |
| `nemotron-3.5-lightning-30b-nvfp4-dspark-1m-vllm.yaml` | vLLM | the 262k recipe with exactly `max_model_len: 1000000`, `gpu_memory_utilization: 0.91` | A variant of the archived 262k arm; slower (72.2 t/s), memory-heavier (0.91); its question (the card's 1M claim) is closed. | [`AGENTS.md`](AGENTS.md) §"Nemotron-3.5-Lightning — 1M-context arm"; receipts `~/benchmarks/nemotron-1m-20261012/`. |
| `nemotron-3-super-120b-a12b-nvfp4-vllm.yaml` | vLLM 0.29.0 | true **123.6B total / ≈12.2B active**; 80.30 GB / 74.83 GiB; unique single-node 262,144 window (7,659,632-token pool, 29.22×) | **Ranks below the rejected Mistral-Small-4:** C1 **15.83 ± 0.19** @ d0 is 45 % below Mistral and 66 % below Kolibri-1, and batching does not close it (1.93× for 10×). Quality is 37/37, so speed alone disqualifies it. Also records two boot defects: `--swap-space 0` and the two NVFP4 env vars are unrecognized in vLLM 0.29.0. | Receipt `~/benchmarks/nemotron-120b-20261018/REPORT.md`. |
| `lumine2-9.65b-bf16-vision-tools-vllm.yaml` | vLLM 0.33.0 | 9.65B BF16 vision game-agent on Qwen3.5; 17.98 GiB weights; Apache-2.0, ungated; no throughput ladder | **Retired 2026-12-17 — deterministic llama-benchy coherence-gate failure**: four healthy boots (`perf:healthy:clean`, oom clean, TTR ~260 s, quality battery mostly passing) all failed at d0 c1 with `Coherence test FAILED: Expected 'Paris'. Got: The capital of France反过来...`, leaving `throughput.cells` empty; the BC chat template adds no implicit thinking prefix and no recipe knob changes the answer. | [`recipes/explore/LUMINE2-SNAPSHOT.md`](../../recipes/explore/LUMINE2-SNAPSHOT.md) §Assessment outcome; receipt `run-fd509c81bcb8`. |

## Archived mods and build files

The vLLM Kolibri plugin mod and the TensorFold launcher are **lane-local mods with no shipped user**
after this pass. They moved beside the archived recipes so the archived arms still resolve
`mods/<name>` adjacent to themselves:

| moved item | from | why |
|---|---|---|
| `mods/install-kolibri-plugin/` | `recipes/explore/mods/` | every user (FP8 base + the three 4-bit packs) is archived |
| `mods/kolibri-drafter-launcher/` | `recipes/explore/mods/` | its only user (the TensorFold drafter arm) is archived |
| `Dockerfile.kolibri1-tensorfold-drafter` | `recipes/explore/` | build provenance for the retired drafter image; `Dockerfile.kolibri1-llamacpp` stays for the archived APEX arm's build provenance |
| `mods/vllm-fused-qkv-per-shard-scale/` | `recipes/explore/mods/` | archived 2026-12-22 with its only user, the MiMo-V2.6 trial; per-shard ModelOpt fused-QKV scales |
| `mods/vllm-mimo-diffkv-segment-guard/` | `recipes/explore/mods/` | archived 2026-12-22 with the MiMo-V2.6 trial; forces the 2D tile-loop path on sm_121 |
| `mods/vllm-mimo-content-probe/` | `recipes/explore/mods/` | archived 2026-12-22 with the MiMo-V2.6 trial; rank-0 content/reasoning probe |
| `mods/vllm-mimo-diffkv-forward-diag/` | `recipes/explore/mods/` | archived 2026-12-22 with the MiMo-V2.6 trial; read-only forward-attention diagnostic |
| `test_kolibri_plugin_mod.py` | `tests/` | the mod is no longer shipped, so its guard is no longer auto-discovered; run it manually as `uv run python -B -m unittest attic.explore.test_kolibri_plugin_mod` |
| `mods/haru-4b-realtime-launcher/` | `recipes/explore/mods/` | its only user (the Haru-4B duplex probe) is archived |

The archived recipes are **frozen provenance**: do not retune them, and do not clear a
`sparkrun recipe validate` warning by editing them — `attic/` recipes are not part of the registry
gate.

> **Tracking note.** The recipes, mods and this manifest are tracked and distributed with the registry.
> If a future ranking reverses a call, move the recipe back to `recipes/explore/` and delete its row
> here (and move its mod back if it has one).

*Archived 2026-10-13 by the first Explore selection pass; extended 2026-10-18 (Nemotron-Super),
2026-10-19 (the 10-arm Pareto sweep under the owner's speed / concurrency / accuracy / size directive),
and 2026-12-22 (ranked conservation retirement of the Kolibri-1 APEX, MiMo-V2.6-Flash, Twil-8B, and
Nemotron-3.5-Lightning arms).*

# Probes

| file | status |
|:--|:--|
| [`zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap.yaml`](zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap.yaml) | Archived 2026-10-19 as a measured probe — the shipped Mellum GGUF with `--no-mmap` removed; mmap ON lost C1/C2/C5/C10 in a same-window pair (worst C5 -5.7 %), so the platform default stands. Receipt `~/benchmarks/mellum-mmap-20261019/`. |
| [`zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml`](zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml) | Retired 2026-11-20 — the maintained copy of the same A side (revision `4159d684`, the `--load-mode none` successor spelling plus `--metrics`), kept in `recipes/explore/` from 2026-10-29 until this pass. Same-window pair against the shipped arm, mmap ON vs OFF: **C1 108.80 vs 110.64 · C2 151.78 vs 151.87 · C5 196.48 vs 208.28 · C10 143.45 vs 144.82** t/s (worst cell C5 −5.7 %), so mmap ON lost on every measured axis and the platform default stands. Receipt `~/benchmarks/mellum-mmap-20261019/`. |
| [`zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm.yaml`](zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm.yaml) | Retired 2026-11-19, TP=4 — measured: ladder 26.20/40.66/63.96/69.80 t/s, house **37/37**, needle 20/20 at 32k and 131k, BFCL **1112/1240 = 89.68 %**. Receipt `head:~/benchmarks/h2h-20261107/zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm/`. |
| [`zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm-boot2.yaml`](zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm-boot2.yaml) | Retired 2026-11-19, TP=4 — second-boot twin (comment-only copy; the register refuses two rows on one recipe path): **33.09±2.50 / 44.91±3.50 / 59.71±10.50 / 69.86±7.41 t/s** (C1 +26.3 %, C5 −6.7 % vs boot 1). Receipt `…/zz-beam-…-boot2/ladder.json`. |
| [`zz-ernie-5.5-flash-base-tp4-sglang.yaml`](zz-ernie-5.5-flash-base-tp4-sglang.yaml) | Retired 2026-11-19, TP=4 — **refused boot** by the engine, not by a flag: task `sparkrun_e59088ba4d0f3858_3780b01ec8c1` loaded all 128 shards, then `Capture cuda graph failed: … Unsupported architecture for sparse decode fwd` — FlashMLA has no SM12x sparse-decode kernel. Per-rank `MemAvailable` minima 14.79–15.04 GiB. |
| [`zz-kimi-k3.1-pro-pruned75-load-format-dummy-vllm-tp4.yaml`](zz-kimi-k3.1-pro-pruned75-load-format-dummy-vllm-tp4.yaml) | Retired 2026-11-19, TP=4 — measured parameter-floor isolator: `--load-format dummy` dive **112.05/109.84/108.20/109.46 GiB**, floors **5.012/7.565/9.170/7.856 GiB**; the ≥6 GiB falsifier is not met. Receipt `head:~/benchmarks/tp4-20261111/zz-kimi-…-dummy-vllm-tp4/mem-floor.json`. |
| [`zz-spark-x2.6-4b-fp8-ngram-sglang.yaml`](zz-spark-x2.6-4b-fp8-ngram-sglang.yaml) | Retired 2026-11-20 — **measured-rejected 2026-10-25**: NGRAM spec decode is slower than plain decoding at every rung. Paired, same node `.30`, same window, n=5, NGRAM vs plain: **38.0 / 69.6 / 134.7 / 189.0** against **40.3 / 75.7 / 143.8 / 214.8** t/s at c1/2/5/10, i.e. **−5.7 % C1 to −12.0 % C10**; the pre-registered falsifier (spec C1 ≤ plain C1) fired and there was no breadth sweep. The route was NGRAM because the checkpoint carries no mtp/nextn/draft keys (config read 2026-10-25) and the family census has no drafter. Receipt `head:~/benchmarks/tplt4-20261024/sparkx26/` (`ladder-ngram.yaml`, `ladder-plain-ctl30.yaml`); serve stopped by literal task id, 0 containers after. |
| [`zz-spark-x2.6-4b-int8-sglang.yaml`](zz-spark-x2.6-4b-int8-sglang.yaml) | Retired 2026-11-20 — **measured-rejected 2026-10-22 at the kernel level**: `XHToken/Spark-X2.6-4B-INT8` (4.47 GB W8A8, quant auto-detected) loads in **28.08 s / 5.47 GB** and then dies **57 s in, before serving one request**, in prefill CUDA-graph capture — `int8_scaled_mm` → `NotImplementedError: No implemented int8_scaled_mm for current compute capability`. GB10 is **sm_121** and the pinned `v0.5.22-cu130` build ships no INT8 GEMM kernel for it, so no ladder or quality cell exists: a hardware/build gate no recipe knob reaches. Re-booted 2026-11-03 and failed identically at t=98 s, so the verdict stands. Receipt `head:~/benchmarks/spark-x26-20261022/` (`boot-int8.log`, `serve-int8.log`); task `sparkrun_f30a2cdba68653a9_64af2f7668b6` on `.35`, container removed, 0 containers after. |
| [`kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4.yaml`](kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4.yaml) | Retired 2026-11-21, TP=4 — **fit rejection, then the engine's KV-init contract**: the 442.85 GiB body is **110.71 GiB/rank**, and the weight-tensor allocation alone took host `MemAvailable` to **0.79 / 1.79 / 2.03 / 4.07 GiB**. Never served one request. Receipts `head:~/benchmarks/fit-kimi-eager-20261110/`, `head:~/benchmarks/h2h-20261107/kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4/`. |
| [`kimi-k3.1-pro-pruned75-mxfp4-dspark-vllm-tp4.yaml`](kimi-k3.1-pro-pruned75-mxfp4-dspark-vllm-tp4.yaml) | Retired 2026-11-21, TP=4 — the same body plus `LithosAI/Kimi-K3.1-Pro-DSpark` (`d791d217`) as a `dspark` speculator. The drafter's **config bind is proven** without a serve (4,598,107,009 params, 5 layers, first layer `model.layers.93…`); the arm was rejected on fit because rank 0 carries 4.19 GiB on top of a body that already did not fit. Receipt `head:~/benchmarks/h2h-20261107/kimi-k3.1-pro-pruned75-mxfp4-dspark-vllm-tp4/` (`serve-0.log`). |
| [`kimi-k3.1-pro-pruned75-mxfp4-vllm-tp2-pp3.yaml`](kimi-k3.1-pro-pruned75-mxfp4-vllm-tp2-pp3.yaml) | Retired 2026-11-21, six nodes TP=2 x PP=3 — **memory answered, serving refused**: six distinct stages loaded, **75.25-76.31 GiB/rank** of weights, KV **20.1-22.8 GiB/rank** at util 0.82, rank minima 19.9-29.4 GiB, no guard trip; boots 5 and 6 died in KV-cache allocation (64-token kernel blocks against a 5,760-token manager block). Receipt `head:~/benchmarks/tp4-20261111/kimi-six/` (`receipt-boot5.md`, `receipt-boot6.md`, `receipt-window.md`). |
| [`zz-haru-4b-bf16-duplex-s2s-vllm-omni.yaml`](zz-haru-4b-bf16-duplex-s2s-vllm-omni.yaml) | Retired 2026-12-22 — **no usable registry quality instrument for duplex S2S**: the only executable surface is the OpenAI-Realtime WebSocket at `/v1/realtime?duplex=1` (`readiness.inference: false`, no `/v1/chat/completions`, so the house battery cannot speak to it); no tool in `tools/` or registry mod speaks `/v1/realtime` or evaluates duplex audio/transcripts; the mod's `probe.py` (archived beside this arm at `attic/explore/mods/haru-4b-realtime-launcher/`) is an unpaced synthetic-vowel boot fixture that disclaims real-time behaviour and reply quality. No owner requirement. Boot probe 2026-11-20: 9/9 frames, ~69 ms step median; receipt `head:~/benchmarks/tp2-completion-20261120/haru-4b/`. Ranked #14 by `tools/retire-select.py` at `eb883bac`. |
- `recipes/explore/ternary-bonsai-2.5-27b-q2_0-multimodal-llamacpp.yaml`: Dominated by its own 2-bit ternary multimodal sibling already in the lane: ternary-bonsai-2-9b-q2_0-llamacpp delivers C1 75.5 / C2 129.2 / C5 152.0 / C10 129.8 t/s from 2.38 GB, versus 27.4 / 49.0 / 63.9 / 51.7 t/s here, so the 27B adds no distinct capability (both are vision GGUF arms). The receipt is otherwise sound (measured, OOM clean, TTR 23.7 s, contract/bfcl/hard/needle all full marks on their cases), but house quality is 2/4 with genuine misses on reverse-string and modular arithmetic, far below the lane's 37/37 standard, and the 4-case house / 2-case bfcl / 2-depth needle battery is too thin to rank. C1 27.4 falls under the lane's 40 t/s slow threshold and C10 51.7 is well below the 116.27 easy-traffic bar and the small sibling's C10. No tunable knob in the recipe can close a 2.7x C1 and 2.4x C5 gap, so no retest is warranted; archive to attic/explore/ with the receipt.
- `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: Dominated on node count and throughput: 4 nodes at C1 22.55 / C10 41.40 t/s versus one-node Mellum2.1 110.5/186.0, Nemotron 63.3/144.2, Spark-X2.6 FP8 40.8/217.6, and Ling-3.0 45.5/85.9; quality is a 10-case screen with a GSM8K hard miss against the lane's 37/37 batteries. Measurement completed cleanly (OOM clean, full ladder plus quality), so no tunable knob or measurement gap justifies a retest.
- `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: Dominated on the lane's own ordering. The lane is a one-node lane and every measured selection arm is 1 node; this arm is 2 nodes (TP=2), so it loses the node-count tie-break before speed, accuracy or memory are read. The fully measured ladder (`rcpt-3e97018fc4b9`: C1 31.07 / C2 45.98 / C5 62.55 / C10 83.48 t/s at TTR 433 s) is behind the 1-node `nemotron-3.5-lightning-30b-a3b-nvfp4-vllm` (63.27 / 90.81 / 122.27 / 144.15 t/s at 20.1 GiB), `poolside-laguna-xs-2.1-nvfp4-dflash-vllm` (55.3 / 83.1 / 133.7 / 141.3 t/s at 21.6 GB + 0.9 GB draft) and `mellum2.1-12b-a2.5b-q4km-thinking-llamacpp` (110.5 / 154.3 / 208.3 / 186.0 t/s at 8.07 GB). Its quality screen is thinking-off and therefore not capability evidence against the lane's thinking-on 36–37/37 bar; independently, the arm's only unshared axis, vision, has no image case in any receipt, so it is not a measured gap. The two earlier unmeasured runs (incomplete schedule; c10 prefill guard) are superseded by the clean third receipt, and no knob moves the 2-node, 31 t/s C1 class, so the spare retest is not warranted.
- `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: Dominated on throughput with no measured quality edge. C1 27.3–30.6 t/s is below Ling 49.7, APEX-24bpw 63.2, Laguna-XS 55.3, Nemotron-Lightning 63.3, Flint 73.0, Mellum 110.5, Bonsai 75.5 and Spark-X2.6 FP8 40.8, and below its own retired FP8 predecessor (47.2); C10 105.1–105.8 trails Laguna-XS 141.3, Nemotron 144.2, Flint 133.7, Mellum 186.0, Bonsai 129.8 and Spark-X2.6 FP8 217.6. Quality is only the 12-case factory suite (2–4 cases per axis, all 1.0), not the lane's 37/37 house bar or 262k needle, so it cannot contest Ling's accuracy slot; at best-case quality it would still sit beside a faster Ling (49.7 C1, 77 GB) with no measured speed or size advantage. No distinct capability gap is demonstrated, so a retest cannot change the outcome.
- `recipes/explore/xing4.1-preview-285b-a17b-nvfp4-tp4-sglang.yaml`: Dominated on throughput, node count, and measured quality: 73.05 t/s at C10 on four nodes versus 141–218 t/s for the single-node Explore keepers and 122.8–160.9 t/s for the fleet's measured 4-node 1M-context arms, at house 3/4, hard 1/2, BFCL 0/2 — below the lane's 37/37 bar. The 1M-context differentiator is unmeasured past 8k and is not unique to this arm. Archived to attic/explore/.
- `recipes/explore/ling-3.2-air-tp4-sglang.yaml`: Loses the lane's node-count-first tie-break: absolute 56.7 C1 / 195.2 C10 is only 14.2 / 48.8 t/s per node, below the one-node arms, and its quality battery is incomplete (house 2/4; needle only to 8k; 262k configured but not depth-tested). One-node Kolibri-1-apex-24bpw already covers 262k with 37/37 house and 3/3 needle at 262k.

- `recipes/explore/zz-ripple-65b-preview-bf16-tp2-vllm.yaml`: Retired to `attic/explore/` 2026-12-16 under the pool-cap conservation pass; the unquantized Ripple-65B BF16 TP=2 quality-control cell. Receipt `head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-bf16-tp2-vllm/`.
- `attic/explore/zz-declined-flung-8b-engine.yaml` — archival tombstone for update finding `03395385193e` (`ElectricGoal/flung-8b-engine`), declined 2026-12-16; not a runnable arm.

## Ranked retirement for the lingsante arm (2026-12-18)

Ranked list `tools/retire-select.py --json --now 2026-12-18T05:00:52+00:00 --base fcaa4cb0`
(base `fcaa4cb040d4db3d2083d12b5e5b9df6db0bd309`), retired as the paired conservation
retirement for `recipes/explore/lingsante-3.1-air-vl-mxfp4-tp1-sglang.yaml` added in PR #648.
It is the #1-ranked `explore` arm on that list (score 48.6).

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `minicpm5-15b-a2.5b-q4k-mxfp4-q8-llamacpp.yaml` | llama.cpp (`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-e18d1b2-20261216`) | GGUF-only MiniCPM5-15B-A2.5B mixed Q4_K/MXFP4/Q8_0 quant sibling (8.41 GiB, 4.82 bpw); never booted | not measured (authored, unbooted) | — |

*Archived 2026-12-18 under the recipe-conservation gate.*

## Ranked conservation retirement for the Mistral lane (2026-12-22)

Ranked list `tools/retire-select.py --json` at base `13a018065c446e9b2bb051a65b725d5834f93c9f`
(the PR #822 merge base after #805 merged), retired as the paired conservation retirements for the
two `recipes/mistral/` NemoChonk Nano recipes. They are the #1 and #2 eligible arms on that list
(scores 49.5 and 49.3, both `failed` verdicts).

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `kolibri-1-apex-24bpw-llamacpp.yaml` | llama.cpp (fork `kolibri1`) | the 2026-10-19 kept smallest-262k GGUF arm (22.70 GiB, 10-slot recipe) | C1 **63.24 ± 0.50**; ladder 63.83 / 113.35 / 98.30 / 78.62; house 37/37; needle 3/3 @32k/131k/262k | `~/benchmarks/kolibri-gguf-20261018/`, `~/benchmarks/kolibri-apex-suite-20261020/`, `~/benchmarks/spares-20261026/` |
| `mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml` | vLLM nightly (NVFP4) | TP=2 309B-total / 15B-active omni trial; text-only 131,072-token cell; four lane-local mods archived with it | none — never reached a ladder or quality cell (zero-attention diffkv loop, `rcpt-93ca985f7032`) | — |

*Archived 2026-12-22 under the recipe-conservation gate.*

## Operator drain for retired zz probes (2026-12-22)

- `recipes/explore/zz-sensenova-loop-9b-bf16-thinking-ref-vllm.yaml` — boot-verified 2026-11-20 on `.30` on the reference transformers route (receipt `head:~/benchmarks/tp2-completion-20261120/sensenova-loop-9b/`), one chat completion; no serving measurement path (one request at a time, no batching, no paged KV). llama.cpp registers no `sensenova_loop`, vLLM PR #64832 and SGLang PR #47281 were unmerged. Retired 2026-12-22 to `attic/explore/zz-sensenova-loop-9b-bf16-thinking-ref-vllm.yaml`; model `sensenova/SenseNova-Loop-9B` retained in the archive for provenance.
- `recipes/explore/zz-ripple-65b-preview-nvfp4-tp1-vllm.yaml` — measured-rejected 2026-11-20: ladder **4.0 / 7.7 / 17.2 / 25.3 t/s** at c1/c2/c5/c10, house **36/37** @4096 (miss `hard-arith-1`), TEB 100 (15/15, 0 partial), KV grant **796,898 tokens = 1.52×** at 524,288, shipped util 0.78. The hard tier (n=200) is unmeasured (GSM8K/ARC 90–120 s per case, 6–7 h/arm; partial attempts stopped after 100 min) and the needle at 524,288 was 0/3 with the confound attributed (64-token default budget at depths 10/50; earlyoom SIGTERM at depth 100 under util 0.90); neither gap reverses a 36/37 result that loses every lane axis. Retired 2026-12-22 to `attic/explore/zz-ripple-65b-preview-nvfp4-tp1-vllm.yaml`; receipts `head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-nvfp4-tp1-vllm/`, `head:~/benchmarks/tp2-completion-20261120/ripple-nvfp4-tp1/`, and `head:~/benchmarks/tp2-depth-20261120/ripple-nvfp4-tp1/`.

## Ranked retirement for the Sage Q4_K_M arm (2026-12-22)

Promotion assessment for `recipes/explore/zz-sage-a1.5-35b-a3b-q4km-llamacpp.yaml` — **retire, do not
promote**. The 2026-11-20 ten-slot ladder (receipt
`head:~/benchmarks/tp2-completion-20261120/sage-a1.5-35b/`) measured C1 72.1 / C2 99.9 / C5 100.2 /
C10 85.2 t/s at prefill 1971.2 / 1861.0 / 1748.1 / 1674.6, house **36/37** (EASY 19/19, HARD 17/18);
C10 85.2 misses the lane bar 116.27. The single miss `hard/trick-1` is a deterministic model reasoning
loop, not a serve defect — **4/4** empty replies across 2026-11-20 and 2026-11-22 (3/3 in 108/111
requests, receipt `head:~/benchmarks/sage-20261122/run.md`; 200 `finish_reason=length`, `content=""`,
16,063 chars of `reasoning_content` at 4096 tokens). The checked-in recipe shipped `parallel: 4` while
the measured ten-slot ladder booted `-o parallel=10`, so it never carried the measured geometry.
Retired sibling: `attic/explore/zz-sage-a1.5-35b-a3b-fp8-sglang.yaml`.

*Archived 2026-12-22 under the recipe-conservation gate.*

## Ranked conservation retirement for the Muse-Glimmer 1.5 additions (2026-12-22)

Ranked list `tools/retire-select.py --json` at base `62b34484ca9477df7b1542fd82849f2f9222dc96`,
retired as the paired conservation retirements for the two `recipes/muse/` Muse-Glimmer 1.5 recipes.
They are the #1 and #2 eligible arms on that list (scores 43.6 and 43.5).

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `twil-8b-bf16-reasoning-sglang.yaml` | SGLang `v1.0.0-cu130` | eval-only 8.79B dense Granite-4.2 derivative; authored 2026-11-16; booted 2026-12-01 with chat PASS; non-commercial license | none — no throughput or quality cell | boot PASS in [`PIN-CVE-AUDIT-20261201.md`](../../mad-science/PIN-CVE-AUDIT-20261201.md); no receipt file |
| `nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml` | vLLM 0.32 nightly | 30B-A3B Nemotron-H hybrid (Mamba-2 + MoE + attention), 20.10 GiB weights, 32,768-token window | C1 **63.27 ± 0.65**; ladder 63.27 / 90.81 / 122.27 / 144.15 t/s; house **37/37** @2048; standard suite 87/100 | `~/benchmarks/reasoning-candidates-20261021/`, `~/benchmarks/tp12-20261103/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm/` |

*Archived 2026-12-22 under the recipe-conservation gate.*

## Operator drain for retired zz probes (2026-12-23)

- `recipes/explore/zz-edge0-145b-nvfp4-latentmoe-strata.yaml` — retired 2026-12-23 to `attic/explore/zz-edge0-145b-nvfp4-latentmoe-strata.yaml`: full single-node serving assessment on `.35` via the autofactory lease path (lease `lease-d51b4158ce6f`, cluster `98577d6426e2881f_43f3513cda2b`; receipt `head:~/benchmarks/edge0-145b-assessment-20261223/`): healthy boot, `/v1/models` `n_ctx` 131072, ladder C1 **24.40 ± 3.65**, C2 27.61 ± 0.99, C5 28.20 ± 0.21, C10 **29.23 ± 0.16** t/s (E 0.120), house battery **37/37** at 4096 thinking-on, BFCL tool-call **15/15**, needle at 131072 **3/3 PASS**; clean stop, no OOM. Misses the lane's single-node bar (C1 ≥ 69.28, C10 ≥ 116.27 t/s); owner ruling #87 had already settled the license.
