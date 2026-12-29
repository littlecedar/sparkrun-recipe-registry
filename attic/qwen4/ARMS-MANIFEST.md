# `attic/qwen4/arms/` — archived Qwen4 recipes

**What this is.** Every Qwen4 recipe that is **not part of the production surface** in
`recipes/qwen4/`. After the 2026-10-14 cut `recipes/qwen4/` ships exactly **two** recipes — the
fastest TP=1 (`…-solo-vllm-b12x`, one Spark) and the fastest TP=2 (`…-labquant-sglang`, the
re-pinned balanced base) — plus its guides, the same convention the `ds4` lane uses. Everything else
lives here, **tracked** (so it is never lost) because a `bench_*` id is the provenance of a result
and the recipe file is convenience for reading what that id ran.

**Why they are here, not in `recipes/qwen4/`.** `recipes/qwen4/` is a shipped artifact (distributed
over git to nodes and third parties). An arm variant whose finding is closed, a contributor recipe we
do not run, or an alternative-runtime recipe nobody benchmarks is clutter there and a hazard to the
next reader, who cannot tell a live recipe from a dead one. See `AGENTS.md` §8 (sprawl
policy).

**Archive criterion.** A recipe came here if it is **not a production lane** and its filename is named
by **no live benchmarking profile** in `benchmarking/` (checked by literal `grep -rF`; the two
`zz-*-metrics` instrumented arms failed this test and were **kept** in `recipes/qwen4/` through the
first harvest wave, then moved here in the second wave *together with* the benchmarking cleanup —
i.e. they are here now because the production directory was narrowed to the shipped recipes, not
because their profiles were deleted). Nothing in `recipes/`, `benchmarking/`, `tools/`, or `tests/`
globs `recipes/qwen4/*.yaml` in a way that a move breaks. **Do not re-add these to `recipes/qwen4/`;
run them by path from here.** `sparkrun` runs a recipe by path, and `AGENTS.md` §6 shows the by-path
invocation.

## Contents

- [Manifest](#manifest)
  - [Wave 1 — zz- experiment variants (archived 2026-10-04, first harvest)](#wave-1--zz--experiment-variants-archived-2026-10-04-first-harvest)
  - [Wave 2 — closed-question arms (archived 2026-10-04, second harvest)](#wave-2--closed-question-arms-archived-2026-10-04-second-harvest)
  - [Wave 3 — production-directory narrowing (archived 2026-10-04, third pass)](#wave-3--production-directory-narrowing-archived-2026-10-04-third-pass)
  - [Wave 4 — production-directory cut to one TP=1 + one TP=2 arm (archived 2026-10-14)](#wave-4--production-directory-cut-to-one-tp1--one-tp2-arm-archived-2026-10-14)
  - [Wave 5 — the TP=4 shape closed (archived 2026-10-22)](#wave-5--the-tp4-shape-closed-archived-2026-10-22)
- [Provenance notes](#provenance-notes)
- [Benchmarking profiles archived with these arms (2026-10-15)](#benchmarking-profiles-archived-with-these-arms-2026-10-15)

## Manifest

### Wave 1 — `zz-` experiment variants (archived 2026-10-04, first harvest)

| file | parent | one-line delta | why archived |
|---|---|---|---|
| `zz-labq-bisect-fp8triton.yaml` | labquant | appends `--fp8-gemm-backend triton` | §7 bisect ladder complete; no profile references it |
| `zz-labq-bisect-loadauto.yaml` | labquant | `load_format: auto`, drops prefill-graph-disable | superseded; the loader question is closed (§11) |
| `zz-labq-bisect-nomoe.yaml` | labquant | drops `--moe-runner-backend flashinfer_cutlass` | superseded; the backend requirement is established (§7g) |
| `zz-labq-bisect-nospec.yaml` | labquant | removes the 5 `--speculative-*` keys/flags | **duplicate** of `zz-lq-nospec-matched.yaml` (only `metadata.description` differs) |
| `zz-labq-nospec-meas.yaml` | labquant | no-spec, for acceptance measurement | **duplicate** of `zz-lq-nospec-matched.yaml` |
| `zz-labq-prefilloff.yaml` | labquant | *claims* prefill-graph-off; **implements none** | **duplicate of the labquant parent** after comment-stripping; the arm it names cannot be built by override (§7f) |
| `zz-lq-specflagcheck.yaml` | labquant | *claims* a spec-flag check; **implements none** | **duplicate of the labquant parent**; a re-labelled copy |
| `zz-rk-steps1.yaml` | RadixArk | `speculative_num_steps 3→'1'`, draft tokens `4→'2'` | steps=1 arm measured (journal `bench_b11ea1185538`); superseded |
| `zz-rk-steps1-metrics.yaml` | RadixArk | as above + `--enable-metrics` | as above; instrumented steps=1 arm |

### Wave 2 — closed-question arms (archived 2026-10-04, second harvest)

These were live arms in `recipes/qwen4/` through the 2026-10-04 morning session. They are archived
now because the question each answers is **closed** and the finding is captured in the WORK doc.
Several **are** cited by narrative sections of `WORK.md`/`JOURNAL.md` — that is expected and fine: the
archive keeps the file so the citation still resolves.

| file | parent | one-line delta | why archived | finding lives in |
|---|---|---|---|---|
| `zz-rk-fp8kv.yaml` | RadixArk | `kv_dtype: fp8_e4m3` only | **W1 CLOSED — config-level NO.** Boots, allocates an fp8 pool (`#tokens 2728960`), then dies in CUDA-graph warmup: `ValueError: unsupported SM121 QSA call` (SM121 QSA decode needs BF16 queries). Do not re-open. | WORK §15; `.scratch/q4/boot-evidence/w1-fp8kv-logs/` |
| `zz-rk-nospec.yaml` | RadixArk | removes the 5 `--speculative-*` keys/flags | NEXTN acceptance measured on both checkpoints; the spec-vs-nospec ablation is spent. | WORK §6 item 0 |
| `zz-rk-nospec-matched.yaml` | RadixArk | as above, matched-profile variant | duplicate/of the same spent ablation | WORK §6 item 0 |
| `zz-lq-nospec-matched.yaml` | labquant | no-spec labquant arm | spent ablation; still referenced by `tools/gate-37111-design.md` as a control (citation preserved) | WORK §6 item 0 |
| `zz-labq-fastboot-sglang.yaml` | labquant | `fastsafetensors` + `0.91` mem-fraction (W13 infra variant) | W13 delivered as an infra variant, documented NOT a comparison arm, and never booted. Shipped default stays on `safetensors`. | WORK §6 item 12; this session's NOTES |
| `zz-labq-iscale-radixark.yaml` | labquant | `mods/fix-labquant-expert-input-scale` (the `input_scale` arm) | Coherence **FAILED**; this is the arm whose out-of-band write contaminated the shared runtime cache (WORK §7l). No live profile names it (`bench_66600aa2c662` is the provenance). | WORK §7l |
| `zz-labq-iscale-clamp-median.yaml` | labquant | sibling of the above (variant iscale arm) | Same closed `input_scale` line; no live profile names it. | WORK §7l |
| `mods/fix-labquant-expert-input-scale/` | — | rewrites labquant's collapsed per-expert `input_scale` tensors (73,728 F32 scalars, one shard) toward the RadixArk reference, in place and idempotent | exists only for the two iscale arms above; no shipped recipe or live profile mounts it. Moved here from `mods/` on 2026-10-11, untracked until then. | WORK §7l |

**Do not resurrect any of wave 2 without re-reading its "finding lives in" section first** — each was
closed on evidence, and several close **negatively** (fp8 KV, TRTLLM MoE).

**One candidate was REVERTED out of wave 2 on audit.** `zz-rk-moebackend.yaml` was moved here and
then moved back to `recipes/qwen4/`, because three **live** benchmarking profiles still name it —
`benchmarking/bs-sweep-high.yaml:63`, `benchmarking/rk-nograph-cps8192-k8-16-24.yaml:11,13,24`, and
`benchmarking/lq-graphson-cps8192.yaml:10`. It is the arm §19x's `bench_rk_moebackend`-family boots
ran against ("a replication, not an isolation" — §6 PRIORITY-1 gate iv). **It is back here in wave 3
below**, once the production directory was narrowed to the four shipped recipes. The three profiles
that name it are instrumentation profiles, not production runs; a `bench_*` id citing the arm still
resolves, but no *production* launch reaches for it.

### Wave 3 — production-directory narrowing (archived 2026-10-04, third pass)

`recipes/qwen4/` was narrowed to its **production surface only** (the ds4-lane convention: guides +
shipped recipes). These recipes are not experiment variants; they are contributor recipes,
alternative-runtime recipes, and instrumented measurement arms that were simply not part of the
production set. They are archived here, tracked, with their provenance.

| file | checkpoint | runtime | why archived |
|---|---|---|---|
| `zz-lq-metrics.yaml` | labquant | sglang | Instrumented (`--enable-metrics`) arm; cited by ~6 instrumentation profiles (e.g. `instr-cps4096-vs-2048-k16.yaml`), but not a serving recipe. |
| `zz-rk-metrics.yaml` | RadixArk | sglang | Same, RadixArk; cited by ~5 instrumentation profiles incl. `pool128-cap32-causal-REPL.yaml`. |
| `zz-rk-moebackend.yaml` | RadixArk | sglang | The `--moe-runner-backend` arm (§7g); named by 3 instrumentation profiles. Back to the archive now that the production dir is narrowed. |
| `eugr-qwen3.8-flash-next-nvfp4-radixark.yaml` | RadixArk | vllm-distributed | Contributor recipe (eugr); a third-party vLLM path, not our sglang serving lane. |
| `eugr-qwen3.8-flash-next-nvfp4-cluster.yaml` | RadixArk | vllm-distributed | Contributor recipe (eugr); cluster variant. |
| `qwen3.8-flash-next-nvfp4-vllm.yaml` | RadixArk | vllm-distributed | Cross-runtime competitor; never benchmarked (W12). Its recipe mounts `@eugr/mods/fix-qwen3.8-flash-next-vllm`; the unused house copy `mods/fix-qwen3.8-flash-next-vllm` (a humanrouter `apply-ple-patch.py` wrapper, mounted by no recipe anywhere) was deleted 2026-10-11 — recover it from git history if the eugr dependency is unwanted. |
| `qwen3.8-flash-next-labquant-tp4-sglang.yaml` | local-inference-lab | sglang | TP=4 arm; never produced a number (§6 item 1b). Recovered from git HEAD (the live writer had staged its deletion). Repaired and booted 2026-10-22, then **closed as a checkpoint limit** on a second engine build — see wave 5 and `AGENTS.md` §10.8/§10.9. |
| `ursuciprian-qwen3.8-flash-next-nvfp4-fastqsa4096bigkv-g8-sglang.yaml` | RadixArk | sglang | Contributor recipe (ursuciprian); carries a **non-portable** host bind-mount (`executor_config.volumes`), so it is not shippable as-is. |
| `qwen3.8-flash-next-nvfp4-nvidia-sglang.yaml` | nvidia/Qwen3.8-Flash-Next-NVFP4 | sglang | Accuracy-candidate arm built 2026-10-10 from the RadixArk quality reference with only the checkpoint swapped (blazux head-to-head: NVIDIA 88.8%±1.0 vs RadixArk 86.1%±1.9, +15–22% KV, −7–8% decode on their vLLM route). **BOOT-ANSWERED 2026-10-10: REJECTED on this engine** — the checkpoint's per-layer quant map violates the pinned SGLang loader's block divisibility (`ValueError: The output_size of gate's and up's weight = 320 is not divisible by weight quantization block_n = 128`, scheduler init). Upstream served it on vLLM with engine patches. Adopting needs an engine patch on our pinned image or a vLLM route — its own slice, not a config change. |

### Wave 4 — production-directory cut to one TP=1 + one TP=2 arm (archived 2026-10-14)

Owner decision 2026-10-14: the lane ships **exactly two** production recipes — the fastest TP=1 and
the fastest TP=2 — and everything else goes to the attic; 1M context is droppable. **Five** of the six
shipped recipes were measured in one window on `.34/.35` with `benchmarking/decode-triage.yaml`
(d0/d8192, C1, 5 runs, decode-phase rows only); the sixth (`…-solo-sglang`) failed readiness there and
was **re-measured later the same day** on `.34`. Receipts: `~/benchmarks/q4-*-triage_1014_*.json` and
`~/benchmarks/q4-solo-sglang2-triage_1014.*` on the head.

Decode-phase C1 means (tok/s, mean ± std of 5):

| recipe | nodes | d=0 | d=8192 |
|---|---|---|---|
| `…-labquant-sglang` (**kept**, TP=2) | 2 | 41.32 ± 4.16 | 38.58 ± 2.37 |
| `…-labquant-longctx-sglang` | 2 | 42.47 ± 3.03 | 39.04 ± 3.15 |
| `…-labquant-highcon-sglang` | 2 | 40.10 ± 2.44 | 41.92 ± 5.28 |
| `…-nvfp4-sglang` (RadixArk) | 2 | 36.84 ± 3.42 | 34.44 ± 1.19 |
| `…-solo-vllm-b12x` (**kept**, TP=1) | 1 | 33.92 ± 1.73 | 34.35 ± 1.26 |
| `…-solo-sglang` | 1 | 19.82 ± 2.06 | 20.97 ± 1.02 (re-measured after a readiness fix; `bench_253dd84c9a78`) |

The three labquant TP=2 arms are statistically indistinguishable at C1 (means 40.1–42.5, overlapping
std). The balanced base is kept over the other two on the owner's priority order (equal speed →
memory ↓, accuracy-safe context): it carries the smallest mamba pool (112 vs 128) and no unverified
1M extrapolation.

| file | checkpoint | runtime | why archived | finding lives in |
|---|---|---|---|---|
| `qwen3.8-flash-next-nvfp4-labquant-highcon-sglang.yaml` | labquant | sglang | C1-tied with the base but costs the larger pool (128) + `max_num_seqs 32` (+~0.85 GB/rank, −4.55% KV); it is an aggregate-throughput variant (k≈16–24) this cut does not ship. Pinned `7c4f1bc1`. **REVIVED 2026-10-15** as `recipes/qwen4/qwen3.8-flash-next-nvfp4-labquant-highcon-sglang.yaml` (re-pinned `6c01ac37`, vision-tower mod dropped; measured 2026-10-15 in the k≥16 window — see the lane README and the index row). | `recipes/qwen4/README.md` (old Lane A text, now here); WORK §19x/§19z |
| `qwen3.8-flash-next-nvfp4-labquant-longctx-sglang.yaml` | labquant | sglang | 1M route is a YaRN **extrapolation** with unmeasured quality above ~262k (owner: 1M droppable); C1-tied with the base at the 262k-safe point. Pinned `7c4f1bc1`. | `recipes/qwen4/README.md`; WORK §15 |
| `qwen3.8-flash-next-nvfp4-sglang.yaml` | RadixArk | sglang | Slower on **every** measured cell (C1 36.8/34.4 vs labquant 41.3/38.6). Was the quality reference until the labquant W3 battery landed. | `recipes/qwen4/README.md`; W3 status |
| `qwen3.8-flash-next-nvfp4-solo-sglang.yaml` | RadixArk | sglang | **Re-measured 2026-10-14 (the sixth arm) — `bench_253dd84c9a78`: 19.82 ± 2.06 t/s d=0, 20.97 ± 1.02 d=8192** (decode-phase rows; receipt `~/benchmarks/q4-solo-sglang2-triage_1014.{json,yaml}`). Clear **loser** to the shipped TP=1 arm: ~42% below solo vLLM's 33.92 ± 1.73, far outside its σ. The first in-window attempt's failure was a **port timeout, not an architectural negative** — see the boot-config bullet below. | this row; `bench_253dd84c9a78` |

**Trap for anyone resurrecting the two labquant arms.** They pin `model_revision: 7c4f1bc1…`, but the
labquant mods (`unpack-labquant-ple-nvfp4-to-fp8`, `fix-labquant-modelopt-mixed-flat-schema`,
`demote-labquant-narrow-mxfp8-to-bf16`) now default to the step-5500 revision `6c01ac37…`. The mod
builds the served tree, so running one of these arms as-is would serve `6c01ac37` while the recipe
claims `7c4f1bc1`. Set `MOD_LABQ_REVISION=7c4f1bc1a2d6847e0cbc01ac6b823f00251de8dd`, or re-pin the
recipe, before running one. **The highcon arm was re-pinned and revived 2026-10-15**
(`recipes/qwen4/qwen3.8-flash-next-nvfp4-labquant-highcon-sglang.yaml`, vision-tower mod dropped);
the longctx arm still awaits the same treatment.

**Sixth-arm boot config (2026-10-14, `bench_253dd84c9a78`).** Booted on **`.34`** (`.30` was held by
another workstream), not `.30`; the RadixArk snapshot was **absent** there, so sparkrun
**distributed it successfully** — 125.96 GiB, 244 s, 2 streams. **This contradicts the recipe
header's "distribution FAILS to a node that does not already hold this checkpoint" comment**
(the 16 MiB safetensors-index inventory limit); a plain `sparkrun benchmark performance` with no
special flags copied the 418-shard export intact. The load-bearing change is the recipe's new
`readiness: {inference: true, port_timeout_s: 3600}` block: the port opened at **TTR 3477 s
(endpoint wait 3458.9 s port, 15.7 s health)**, i.e. **1.9× sparkrun's default `port_timeout_s` of
1800 s** — the default is exactly what failed on 2026-10-14. `GET /v1/models` returned
`RadixArk/Qwen3.8-Flash-Next-NVFP4` (the served-name fix holds). Verdict: **stays archived**; the
shipped TP=1 pick is unchanged.

Parent assignment and exact deltas are from `.scratch/q4/recipe_manifest.md` (produced by direct
diff of the parsed documents, not by filename inference) and are reproduced here so the manifest can
be deleted if the scratch tree is reaped.

### Wave 5 — the TP=4 shape closed (archived 2026-10-22)

The wave-3 TP=4 arm was repaired and booted the same day (`AGENTS.md` §10.8, W6) and then booted a
second time on a different engine build (§10.9). Both boots loaded every shard and then refused the
checkpoint in the quant/padding path, so TP=4 is a **checkpoint/export limit of this NVFP4 export**,
not a build a different nightly fixes. Its recipes are frozen here as provenance; TP=2 stays the
shipped topology.

| file | checkpoint | runtime | why archived |
|---|---|---|---|
| `qwen3.8-flash-next-labquant-tp4-v0522-sglang.yaml` | local-inference-lab | sglang | The row above with `container:` alone changed to `lmsysorg/sglang:v0.5.22-cu130@sha256:e3a4f060…` — the boot that closed TP=4: the same `AssertionError` in `process_weights_after_loading` on **all four ranks** after **41/41 shards per rank** (`modelopt_quant.py:2942`; `:2624` on the pinned build). Moved verbatim from the git-ignored `.scratch/w6-v0522/tp4-v0522.yaml` (sha256 `a42f3ca…`) so the receipt's recipe survives the scratch dir. Its `mods:` paths are the scratch file's (`../../recipes/qwen4/mods/…`) and do **not** resolve from `arms/`. |

## Provenance notes

- `zz-labq-prefilloff.yaml` and `zz-lq-specflagcheck.yaml` are **misleading by name**: they promise a
  delta their config does not contain. They are archived rather than deleted precisely because that
  contradiction is itself a finding (a "variant" that is the parent is how a null result gets
  reported against a configuration that was never under test — the `launch.sh --match-bench` guard
  exists for the same failure).
- `zz-labq-bisect-nospec.yaml`, `zz-labq-nospec-meas.yaml`, and `zz-lq-nospec-matched.yaml` are the
  same arm under three labels (4 duplicate pairs among the original 16, per the scratch manifest).
- **The lane's research record and journal also live in this archive directory**
  (`QWEN4-MODEL-OPTIMIZATION-WORK.md`, `JOURNAL.md`) plus the report memos under `status/`.
  Both are git-ignored (they hold internal IPs). The lane's `COOP.md` coordination ledger was
  committed here until 2026-10-10, when it was **removed from git** — coordination ledgers are
  working files, `**/COOP.md` is now git-ignored, and the durable findings were folded into the
  lane's `README.md`/`AGENTS.md`. Keep new hostnames/IPs out of anything tracked (root `AGENTS.md`).

*Archived 2026-10-04 by the harvest/consolidation sessions; the input-scale mod followed on
2026-10-11, when its only consumers — the two iscale arms — were already here. If you resurrect one
of these, move it back to `recipes/qwen4/` (and the mod back to `mods/` for an iscale arm) and
remove its row here.*

## Benchmarking profiles archived with these arms (2026-10-15)

The bs / `max_num_seqs` cliff family in `benchmarking/` was stranded when `recipes/qwen4/` was
narrowed: every arm it was written against is archived here (the RadixArk checkpoint
`qwen3.8-flash-next-nvfp4-sglang.yaml` in wave 4 below; its labquant pair is the still-shipped
`recipes/qwen4/qwen3.8-flash-next-nvfp4-labquant-sglang.yaml` base). No tracked doc cites these nine,
so they moved (plain `mv`, still tracked) out of the curated library and the
`benchmarking/README.md` index was updated:

- `bs-sweep.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (RadixArk cliff checkpoint, §19; labquant pair still shipped).
- `bs4-only.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (its single bs=4 cell rerun on both §19 checkpoints).
- `bs8-only.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (the bs=8 half of the §19 curve).
- `bs-order-reverse.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (reversed cell order on the §19 sweep).
- `bs-cap16-k24.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (named in the profile's own launch line).
- `bs-cap16-fullcurve.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (the `max_num_seqs = 16` cap ladder).
- `bs-cap20-k16-20-24.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (the cap-20 ladder).
- `bs-cap24-k16-20-24.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` (the cap-24 ladder).
- `lq-bs-sweep-high.yaml`: moved from benchmarking/ 2026-10-15; served archived arm `qwen3.8-flash-next-nvfp4-sglang.yaml` from the labquant side — its labquant checkpoint is the still-shipped `…-labquant-sglang` base.

`bs-sweep-high.yaml` **stayed** in `benchmarking/`: this manifest cites it (above) as one of the
three profiles that name `zz-rk-moebackend.yaml`, so its path must keep resolving.
- `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: Dominated by both existing solo Qwen4-35B-A3B arms on every measured cell: C1 15.39 vs 49.10-49.21 t/s, C5 23.94 vs 142.08-143.23 t/s, C10 9.44 (below its own C1) vs 135.47-181.53 t/s, and TTR 697 s vs 243-268 s, with no quality gain (same hard 1/2 and GSM8K miss, house 3/4 vs 2/4-3/4, BFCL/needle 2/2). BF16 weights plus FP8 KV are intrinsically heavier and slower than the MXFP4/NVFP4 exports, so the arm adds no distinct capability; archive under attic/qwen4/ (receipt rcpt-60a51464d3ce, run-328f9037675c).

## Declined update tombstone

- `attic/qwen4/zz-declined-jnjn-qwen4-35b-nvfp4-spark.yaml` — archival tombstone for update finding `f78b80a69869` (`jnjn/Qwen4-35B-NVFP4-Spark` @ `6a9474ca2e8069ee19e01ae71fc84c7e797736e4`), declined 2026-12-16; not a runnable arm. Reason: keep `nvidia/Qwen4-35B-A3B-NVFP4` @ `8e5a3e908c39c939720386f56dccabdcc4da79d1` pending upstream SGLang support (quantized vision tower has no destination under `vision_quant_config=None`, MXFP8 `weight_scale` naming under `modelopt_mixed`, NVFP4 MTP experts outside the documented Qwen4 layout; SGLang PR #41624 open) and a measured SGLang TP=2 delta (the card is vLLM-only, documents a ~3.0 pp GPQA regression at rep1.0 / ~0.8 pp at rep1.1, and its vLLM/DFlash2 throughput is not comparable to the 2026-12-11 SGLang TP=2 receipt).

## Pool-cap retirement (2026-12-15)

Frozen ranked list `retire-949b4908.json` (`tools/retire-select.py --json --now 2026-12-15T00:00:00Z
--base 949b4908`), retired under the 20 TB pool cap. Each line is the ranked-list row — rank · score
· newest evidence · verdict · model GB · family — and the model's disposition.

- `recipes/qwen4/zz-qwen38-next-vllm-tp2-pinned.yaml` — #6 · 58.6 · 2026-12-02 · verdict unknown · 135.3 GB · Qwen3.8-Flash-Next. The W12 cross-runtime vLLM TP=2 probe; its `mods:` entry now resolves `../mods/` from `arms/`. Model `RadixArk/Qwen3.8-Flash-Next-NVFP4` **retained**: cited in `tests/test_cache_audit.py`, `tests/test_qwen4_vllm_ple_mod.py`, `tests/test_retire_select.py`, `tools/README.md` and `tools/qwen4-quality-eval.py`.
- `recipes/qwen4/qwen3.8-flash-next-fp4-local-solo-vllm-b12x.yaml` — #9 · 50.0 · 2026-12-15 · verdict none · 0.0 GB · Qwen3.8-Flash-Next. Model `nvidia/Qwen3.8-Flash-Next-FP4-Local`: the reference scan is empty, but the repo is absent from the head's HF cache, so no bytes were deleted.
- `recipes/qwen4/zz-labq-no-diag.yaml` — #10 · 47.5 · 2026-11-08 · verdict unknown · 106.4 GB · Qwen3.8-Flash-Next. The diagnostic-free labquant probe. Model `local-inference-lab/Qwen3.8-Flash-Next-NVFP4` **retained**: shared with four shipped qwen4 recipes and cited by the labquant mods.

## Declined update tombstone

- `attic/qwen4/zz-declined-wavecut-qwen4-35b-a3b-nvfp4-ninfer-all.yaml` — archival tombstone for update finding `00da1af53f51` (`WaveCut/Qwen4-35B-A3B-NVFP4-NInfer-all`), declined 2026-12-16 as incompatible-engine: `.ninfer` container artifacts served only by the custom NInfer-all engine, with no sparkrun runtime/plugin or SGLang loader; not a runnable arm.
- `attic/qwen4/zz-declined-ryuchen-qwen4-35b-a3b-nvfp4-iq4_nl-basalt.yaml` — archival tombstone for update finding `be1f705c877d` (`Ryuchen/Qwen4-35B-A3B-NVIDIA-NVFP4-IQ4_NL-Basalt`), declined 2026-12-16 as non-loadable format: lossy single-file Basalt/Stralith v0.8.0 bundle with no safetensors/config/tokenizer/processor files and no SGLang/vLLM/Transformers loader; not a runnable arm.
- `attic/qwen4/zz-declined-pefman-qwen4-35b-a3b-nvfp4-v1-phonon.yaml` — archival tombstone for update finding `f7862f0d8a55` (`pefman/qwen4-35b-a3b-nvfp4-v1-phonon` @ `8b426d112168d3b465f0d27b91af86ded09b5f75`), declined 2026-12-22 as incompatible-engine: archived, superseded single-file `.phonon` pack for the Phonon Rust engine with no safetensors/config/tokenizer/processor files and no sparkrun or SGLang loader; not a runnable arm.
- `attic/qwen4/zz-declined-williamliao-qwen4-35b-a3b-nvfp4-mtp-gguf.yaml` — archival tombstone for update finding `6c02910b87c0` (`williamliao/Qwen4-35B-A3B-NVFP4-MTP-GGUF`), declined 2026-12-22 as incompatible-format: unofficial community llama.cpp GGUF conversion (`library_name: gguf`, two `.gguf` files, no config/tokenizer/processor/safetensors) that SGLang cannot serve in place of the pinned vendor `nvidia/Qwen4-35B-A3B-NVFP4` ModelOpt NVFP4 safetensors snapshot; not a runnable arm.

## Engine-bump probe retired (2026-12-22)

`recipes/qwen4/zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml` — the TP=1 A/B probe for moving the
b12x engine pin from `cf5a2a53…` to `ed000ba6…` (revision `c7905098…`), archived at
[`arms/zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml`](arms/zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml).
**Rejected, not folded.** The cited `rcpt-7cd5d9bd4725` (C1 61.13 / C2 94.91 / C5 133.77 / C10
123.76) is the DFlash2 `qwen4-35b-a3b-nvfp4-dflash2-sglang` receipt (item-16470cc1f0e4), not this
probe's; the probe's own performance receipt `rcpt-5a2bc046275f` has `measured=false` (`rc=1`,
`cells=[]`), and `rcpt-e4f09dd90d8b` is boot-only. With no ed000ba6 A/B receipt, the nine shipped
b12x arms stay on `cf5a2a53…`.

## Ranked retirement for the Muse-Glimmer arm (2026-12-21)

Ranked list `tools/retire-select.py --json --now 2026-12-21T23:27:12Z --base 73b8aba3`
(base `73b8aba30ffb254d7032f459bf21e5a007fea57e`), retired as the paired conservation
retirement for the new Muse-Glimmer arm
(`recipes/explore/muse-glimmer-1.5-30b-nvfp4-longctx-vllm.yaml`).

- `recipes/qwen4/qwen4-35b-a3b-nvfp4-solo-vllm.yaml` — #1 overall · 61.6 · 2026-12-12 · verdict failed · 0.0 GB · Qwen4-35B. The Qwen4-35B-A3B NVFP4 solo vLLM arm, archived at `attic/qwen4/qwen4-35b-a3b-nvfp4-solo-vllm.yaml`. Model `primitive-ai/Qwen4-35B-A3B-NVFP4` **retained** in the archive for provenance; no other live recipe references it.
