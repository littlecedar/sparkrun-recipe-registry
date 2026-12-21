# GLM 5.3 lane

**This lane carries no shipped recipes.** Both TP=4 EXL3 TensorFold arms — the
GLM-5.3-Flash 4bpw line (`glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang.yaml`) and the full 753B
3.0bpw line (`glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml`), plus the Flash second-boot twin —
were retired to the attic on 2026-12-21 in operator-selected batch `retire-abac56e6a401` (lane note
`glm`). The lane also carries its **runbook + research archive**: the 3.0bpw line and the TP=2/TP=3
Flash topologies were boot-verified on this cluster outside sparkrun, and a fourth line was attempted
and archived as a proven-negative.

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [Concurrency probes — retired to the attic](#concurrency-probes--retired-to-the-attic)
- [License](#license)
- [Runbook notes and revision pins](#runbook-notes-and-revision-pins)
- [Revision pins](#revision-pins)
- [Attic index](#attic-index)

## Concurrency probes — retired to the attic (measured 2026-11-08)

The shipped Flash arm's ladder peaks at C2 and falls at C5/C10
(`102.36 / 79.49 / 73.37` t/s). Three `zz-` probes isolated the mechanism, ran as
one triad on one image id (`sha256:7f8f1b38…`), and were retired to
[`attic/glm/`](../../attic/glm/ARMS-MANIFEST.md) on 2026-11-19 — the manifest
rows carry each receipt:

| Arm (attic) | Lever | Measured cell |
|---|---|---|
| [`zz-…-nodrafter.yaml`](../../attic/glm/zz-glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang-nodrafter.yaml) | DFlash2 removed: the shim maps `--drafter-repo none` onto the engine's `--no-drafts`, at the mod's `--parallel 8` | **53.20 / 74.29 / 76.47 / 71.25 t/s** C1/C2/C5/C10; C2→C10 −4.1 %, flat inside the C2 sigma, while losing 17.8–48.5 % per rung |
| [`zz-…-parallel.yaml`](../../attic/glm/zz-glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang-parallel.yaml) | slot cap promoted to a key: `--parallel {parallel}` (engine range 1–8) | **100.2 / 117.1 / 84.6 / 79.4 t/s** at the 4-slot cap, still falling past C2 |
| [`zz-…-dflash2k.yaml`](../../attic/glm/zz-glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang-dflash2k.yaml) | config-identical carrier for the k sweep, because the queue plan refuses two rows on one path; the value rides the lease env | same window shipped control **103.25±5.46 / 109.41±31.29 / 94.18±2.62 / 86.65±1.31**, boot2 **105.90 / 120.46 / 96.80 / 86.87** (C2→C10 −20.8 %) |

The C5→C10 fall survives with no DFlash2 at all, so the drafter is not the
cause; the 4-slot leg still falls past C2, so the slot cap is not it either —
the mechanism stays open. Receipts `head:~/benchmarks/h2h-20261107/`
(`receipts/zz-glm-…-{nodrafter,parallel,dflash2k}.json`, `measured: true`).

The k/window lever is a **sweep hook in the shim, not a per-value recipe**:
`recipe_env()` lets exactly `TF_GLM_DFLASH_POLICY` and `TF_GLM_MULTI_WINDOW` win
over its `RECIPE_ENV`, so a boot is `-e TF_GLM_DFLASH_POLICY=fnc5:0.3` (k=5;
`fnc3:0.3` for k=3, shipped value `fnc7:0.3`) or `-e TF_GLM_MULTI_WINDOW=32`
(patch 0069: 16–64, step 8, shipped 64) — nothing else in the production config is
reachable that way. `-o speculative_draft_model=none` is not a no-drafter lever:
sparkrun then prepares a model named `none`.

## License

The **Flash** line is **MIT**; the **DFlash2 drafter is CC BY-NC-ND** — acceptable for this
non-commercial cluster (owner decision 2026-10-11), not for commercial resale. The full 753B line and
its derivatives carry the **Z.AI GLM-5.3 License** (permissive, with the MaaS >$10B security-review
clause). Full map: [`attic/glm/GLM-5.3-RECOMMENDATIONS.md`](../../attic/glm/GLM-5.3-RECOMMENDATIONS.md#licensing-map).

## Runbook notes and revision pins

The runbook bullets and the revision pins below move with the lane's research. The live copy is in
[`attic/glm/AGENTS.md`](../../attic/glm/AGENTS.md).

The Flash 4bpw line's three-part blocker is **closed** for the TP=4 arm — the "a recipe needs a baked
image + a GLM variant of the launcher mod + a `runtime: sglang` shim" note in
[`attic/glm/AGENTS.md`](../../attic/glm/AGENTS.md) was written before the engine image existed on GHCR:

1. **the baked image** — not built here: the upstream `tp4` build is published
   (`ghcr.io/miaai-lab/…@sha256:eb17e092…`, the digest upstream's own `prepare.sh` pulls, re-tagged
   `tensorfold-glm53:v0.6.0` for the trial). Resolved and pinned in the recipe; see its comment for the
   three checks that agree on it.
2. **the launcher mod** — shipped: [`mods/tensorfold-glm-exl3-launcher/`](mods/tensorfold-glm-exl3-launcher/README.md).
3. **the `runtime: sglang` shim** — shipped: the recipe's `command:` is the mod's launcher, which maps
   sparkrun's `--dist-init-addr/--nnodes/--node-rank` onto `tensorfold serve`.

**All three are closed, and the boot is closed too.** The recipe booted 2026-10-18
([Boot receipt](#boot-receipt-2026-10-18)), so the arm no longer rests on the external launcher's
numbers: its own C1/C2/C5/C10 row exists. What a boot cannot settle stays open — a quality battery
through this path (37/37 is still the trial's), a second boot, and the single-stream gap against
98.4.
The other serving lines are unchanged: no booted recipe, and a revive re-stages weights (see the
re-fetch costs under revision pins).

## Revision pins

**Moved to [`attic/glm/AGENTS.md`](../../attic/glm/AGENTS.md#revision-pins-verified-2026-10-14-hub-api--every-nodes-hf-cache)
§"Revision pins" (verified 2026-10-14, Hub API + every node's HF cache).**

| pin | value | where it lives |
|:--|:--|:--|
| Flash EXL3 4bpw checkpoint | `Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold@078455ff` (`main` `76c0b517`) | shipped recipe's `model_revision:` |
| Flash DFlash2 drafter | `incoai/GLM-5.3-Flash-DFlash2@bf582e4e` | shipped recipe's `defaults.speculative_draft_model_revision` |
| EXL3 3.0bpw checkpoint | `bertholomus/GLM-5.3-EXL3-3.0bpw@7f057383` (`main`) | 3.0bpw recipe's `model_revision:` — ~273 GB/node re-fetch after the 2026-10-14 reclamation |
| archived Flash NVFP4 | `RedHatAI/GLM-5.3-Flash-NVFP4@36c184c6` — gone from all nodes, `main` is now `18d55bfd` | archived arm only |
| TensorFold engine | `bertholomus/TensorFold@glm-dsa-tp4` = `ddfad356` (TensorFold 0.6.0) | the 3.0bpw image's build arg; the commit is the whole provenance anchor (that branch carries no patch set) |
| **3.0bpw engine image** | `ghcr.io/littlecedar/littlecedar-sglang:tensorfold-glm53-0.6.0-ddfad35@sha256:366c2d4e…` | the 3.0bpw recipe's `container:` pin (read back from the recipe, 2026-10-29; the earlier `25bb6806…` build is superseded) |

The image row is new (2026-10-18): a **source build** of the unreleased fork branch over
`lmsysorg/sglang:dev-cu13` arm64 manifest `e9aa22ad`, from
[`Dockerfile.tensorfold-glm53-3bpw`](Dockerfile.tensorfold-glm53-3bpw). Cite the `@sha256:` — the
`0.6.0-ddfad35` tag is a convenience. A local-registry derivation taken during the build reported
`44e478f1…`; that is the **local manifest**, not the registry's, and must never be cited as the
pin. The pushed tag resolves to `25bb6806…` (verified from the head with `docker buildx imagetools
inspect`, 2026-10-18), and that is what the recipe carries. Build receipt, including the
build-time gate and the read-only image probe: `~/benchmarks/glm-3bpw-image-20261018/REPORT.md` on
the workstation (its "Push: NOT done" section predates the push).

**The image is built, pushed and booted.** The recipe booted on `.30`–`.33` 2026-10-18 and served: TP=4
rendezvous (`TF_TP_WORLD` is now set from `--tp` — unset, the fork defaulted the world to 2 and
`ncclCommInitRank` failed with NCCL error 4), the first-boot sm_121 JIT (four extensions, and the
wheel's absent `*.cu` sources are now mirrored by the Dockerfile), the `TF_GLM_KV=q5` 1M pool
(1,048,584 slots, 96.27 of 102.86 GiB) and a 100,559-token TTFT of 258.4 s. MTP-3 acceptance is still
the trial's 63.4 % — the smoke's 19/34 drafts is one request. Receipt:
`~/benchmarks/glm-3bpw-boot-20261018/` (`RECEIPT.md`, `NCCL-DEBUG.md`).

The **shipped Flash arm's** two pins now live in its recipe and are what sparkrun re-stages on a
launch; the pins above remain the runbook's. Verified 2026-10-15 against the Hub API: `078455ff`
resolves (97 files, 2026-10-02) and DFlash2 `main` is still `bf582e4e`, and the engine image digest
resolves from the cluster (a read-only `docker manifest inspect` from the head).

## Attic index

Everything below lives in [`attic/glm/`](../../attic/glm/) and answers a question the lane README no
longer carries. Nothing in it is served by the registry.

| File | What it holds | Question it answers |
|---|---|---|
| [`ARMS-MANIFEST.md`](../../attic/glm/ARMS-MANIFEST.md) | Provenance table for the one archived arm (`glm-5.3-flash-nvfp4-dflash-vllm.yaml`), the owner decision, and the "do not re-add" rule | Why was the Flash NVFP4 recipe archived, and what would it take to revive it? |
| [`AGENTS.md`](../../attic/glm/AGENTS.md) | Runbook notes for the boot-verified serving lines (serve commands, host overrides, topologies, metrics, receipts) + the moved revision pins | How do I re-run a GLM-5.3 serving line on this cluster, and which Hub revisions does each pin? |
| [`GLM-5.3-RECOMMENDATIONS.md`](../../attic/glm/GLM-5.3-RECOMMENDATIONS.md) | Research: the two model lines, four checkpoints, topology arithmetic, engines/spec-decode, two concrete serving configs, licensing map, platform risks, sources | Which GLM-5.3 checkpoint/engine/node-count should a future GLM recipe be built from, and why? |
| [`glm-5.3-flash-nvfp4-dflash-vllm.yaml`](../../attic/glm/glm-5.3-flash-nvfp4-dflash-vllm.yaml) | The archived vLLM arm itself (repo B's runtime-formula.json, image- and checkpoint-pinned) | What did the archived recipe actually configure? |
| [`glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang.yaml`](../../attic/glm/glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang.yaml) | Archived arm (retired 2026-12-21 in batch `retire-abac56e6a401`, operator note `glm`) — the GLM-5.3-Flash EXL3 4bpw TP=4 TensorFold recipe; score 9.4, verdict healthy | What did the Flash 4bpw arm configure, and why was it retired? |
| [`glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang-boot2.yaml`](../../attic/glm/glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang-boot2.yaml) | Archived arm (retired 2026-12-21 in batch `retire-abac56e6a401`, operator note `glm`) — comment-only second-boot twin of the Flash 4bpw arm; score 13.4, verdict healthy | Where is the second-boot copy? |
| [`glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml`](../../attic/glm/glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml) | Archived arm (retired 2026-12-21 in batch `retire-abac56e6a401`, operator note `glm`) — the full 753B EXL3 3.0bpw TP=4 TensorFold recipe; score 21.3, verdict healthy | What did the 3.0bpw arm configure, and why was it retired? |

**Row values are the 2026-12-13 paired remeasure (revision `76c0b517`), same measurement class as the 2026-11-08 window control — not the pre-2026-11-08 first-boot ladder.** ABBA pair against the pinned `078455ff` baseline on the same image digest, 4 Sparks, TP=4, 10 samples per cell across 2 legs: C1 **97.5** / C2 **118.9** / C5 **95.9** / C10 **87.2** t/s, versus 96.1 / 110.4 / 93.7 / 86.5 t/s for the same-regime baseline — parity, every cell equal or faster. The apparent 83.0/102.4/79.5/73.4 → 97.5/118.9/95.9/87.2 uplift is a class change, **not a speedup**: those older numbers are the pre-2026-11-08 first boot, and the new values reproduce the 2026-11-08 window shipped control (103.25±5.46 / 109.41±31.29 / 94.18±2.62 / 86.65±1.31; boot2 105.90 / 120.46 / 96.80 / 86.87). Per §Instrumentation and comparability, do not compare these values with pre-2026-11-08 baselines.

TTR **157.1 s** on the paired boot; a separate standalone boot of the same revision measured 337.0 s, so cold-boot TTR still ranges 157–337 s and the 2026-10-18 figure (309.6 s) was a colder first boot. Quality through the recipe path: BFCL 2/2, contract 2/2, hard 2/2, needle 2/2 (2k and 8k), house **3/4** (the `house_hard_mod` miss is identical to the baseline); the trial's 37/37 house figure is still not reproduced on the recipe path. `oom_verdict: clean`.

**Supersedes two stale caveats:** the root README note that the 4bpw row is "a first boot and its quality battery is still unproven" is falsified — these receipts are a second measured boot with a complete quality battery — and the lane's "Still unproven" list drops both "a quality battery through the recipe path" and "a second boot's ladder"; only **concurrency beyond C10** remains unmeasured on this arm. The revision bump changes only `LICENSE`, `LICENSE-GLM-5.3-Flash`, and `README.md` in the model repo — no weight files — so parity is the expected result; license terms for the new revision are unconfirmed (`license_status: unknown`) and need reconciliation with the lane's MIT / CC BY-NC-ND map. Receipts: `rcpt-b1a9cabbd993` (pair) and `rcpt-672a201eddfd` (standalone).
