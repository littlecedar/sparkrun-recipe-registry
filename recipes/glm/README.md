# GLM 5.3 lane

**This lane carries two recipes.** `glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang.yaml` is the
GLM-5.3-Flash EXL3 4bpw TP=4 line, **BOOT-VERIFIED as a sparkrun recipe 2026-10-18** (the boot
receipt below). `glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml` is the full 753B EXL3 3.0bpw
line, over a vendored engine image built the same day and **booted and receipted 2026-10-18**. The lane
also carries its **runbook + research archive**: the 3.0bpw line and the
TP=2/TP=3 Flash topologies were boot-verified on this cluster outside sparkrun, and a fourth line
was attempted and archived as a proven-negative.

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [Shipped arm](#shipped-arm)
- [Harness: the stall rule cannot see this arm (2026-11-08)](#harness-the-stall-rule-cannot-see-this-arm-2026-11-08)
- [Boot receipt (2026-10-18)](#boot-receipt-2026-10-18)
- [Boot-verified serving lines](#boot-verified-serving-lines)
- [License](#license)
- [Runbook notes and revision pins](#runbook-notes-and-revision-pins)
- [Revision pins](#revision-pins)
- [Attic index](#attic-index)

## Shipped arm

| Recipe | What it is | Status |
|---|---|---|
| [`glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang.yaml`](glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang.yaml) | GLM-5.3-Flash EXL3 4bpw (~176 GB) on 4 Sparks, TP=4, TensorFold v0.6.0 + the 106-patch `tp4` engine, DFlash2 drafts, 1M window, RoCE all-gathers. Checkpoint `Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold@078455ff`, drafter `incoai/GLM-5.3-Flash-DFlash2@bf582e4e`, image `ghcr.io/miaai-lab/glm-5.3-flash-exl3-2x-dgx-sparks-tensorfold@sha256:eb17e092…` | **BOOT-VERIFIED 2026-10-18** — TTR 309.6 s, KV pool 5,834,752, ladder C1 83.03 ± 17.74 / C2 102.36 ± 24.01 / C5 79.49 ± 11.34 / C10 73.37 ± 8.44 t/s. |
| [`glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml`](glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml) | Full GLM-5.3 753B EXL3 3.0bpw (~273 GB) on 4 Sparks, TP=4, TensorFold 0.6.0 from the unreleased `glm-dsa-tp4` fork, 1M window with DCP over 4 ranks, the checkpoint's own MTP-3 head. Checkpoint `bertholomus/GLM-5.3-EXL3-3.0bpw@7f057383`, image `ghcr.io/littlecedar/littlecedar-sglang:tensorfold-glm53-0.6.0-ddfad35@sha256:dea76115…` | **BOOT-VERIFIED 2026-10-18; perf + quality MEASURED 2026-10-25 (window 3)** — TTR 2538.9 s on the NCCL-env boot, ladder C1 28.83 ± 1.37 / C2 per-req 28.94 ± 0.99 (agg 37.4) / C5 per-req 26.71 ± 5.44 (agg 76.3) / C10 per-req 28.21 ± 3.49 (agg 145.8) t/s (n=5, decode rows), house @4096 thinking-on **37/37**. Still not measured: a warm-JIT boot, four concurrent 1M windows. |

  The 2026-10-24 pool-era boot of this arm stalled twice before weights load
  (DCP banner, then frozen; NVRM `NV_ERR_NO_MEMORY` on rank 0 at 15:36:57).
  The triage's one-boot experiment RAN the same window (`GLM-BOOT9-TRIAGE.md`
  on the head, updated): at `max_model_len=32768` the stall **reproduces
  identically with ZERO NVRM events** — 17.0 GiB margin, same frozen DCP
  banner, `/v1/models` never bound at 20 min — so **H1 (unified-memory
  exhaustion at the 1M window) is refuted as the sole mechanism**, and **H2
  is refuted by source**: the launcher mod sets `TF_GLM_EMBED_SPLIT=1` and
  `TF_GLM_MTP_REUSE=2` itself (`CONSTANT_ENV`), so the env was correct in
  every boot. Remaining hypothesis **H3, sharpened to NCCL interface
  selection**: this fork transports over *plain NCCL* (`TF_TP_WORLD` +
  `--rank/--master/--master-port`, supplied by the shim), and the lane's own
  "claims not settled" item 2 records that the working 2026-10-13 runbook
  **hand-set `NCCL_SOCKET_IFNAME`/`NCCL_IB_HCA`** — the sparkrun path does
  not, and the signature (rendezvous banner, silent indefinite wait, no
  allocation failures) is an NCCL bootstrap wedged on a wrong-default
  interface on the multi-NIC GB10 nodes. Next-window one-knob experiment:
  the same boot plus the `tp4_start.sh` NCCL vars
  (`-o env.NCCL_SOCKET_IFNAME=… -o env.NCCL_IB_HCA=…`, values read from
  `~/glm53-tf/tp4_start.sh` on the node holding the 2026-10-13 runbook).
  The pool read path remains excluded (977 MB/s sustained through the
  snapshot).
  **Window 2 ran the one-knob experiment (2026-10-24) and it CONFIRMED H3**: with
  `-o env.NCCL_SOCKET_IFNAME=enp1s0f0np0 -o env.NCCL_IB_HCA=rocep1s0f0,roceP2p1s0f0`
  (`NCCL_NET_PLUGIN=spcx` is absent from the image and was dropped) the boot got past the pre-load
  stall to **inference-ready — container-start TTR port-open 2746.273 s / HTTP-ready 2746.298 s**
  (`boot2b-glm-launch.log` in `~/benchmarks/tp4-window2-20261024/`; an earlier board row quoted
  2888.8 s — superseded by the launch-log figure). Pool reads ~95 MB/s with CPU-dequant gaps.
  **Window 3 measured the ladder (2026-10-25,
  task `sparkrun_7d9a3a61b33a29e4_e1ba2bd6f9d9`, quartet `.31`–`.34`, same NCCL env):** TTR
  port-open **2538.9 s** (~42 min — the confirmed env reproduces clean boots; the one-knob fix is
  therefore load-bearing every boot, not a one-off), ladder C1 **28.83 ± 1.37** (peak 29.4) / C2
  per-request **28.94 ± 0.99** (aggregate 37.4) / C5 per-request **26.71 ± 5.44** (aggregate 76.3) /
  C10 per-request **28.21 ± 3.49** (aggregate 145.8) t/s — n=5 decode rows, `--fresh`
  (`glm-perf-ladder.{yaml,json,csv}` in `~/benchmarks/tp4-window3-20261024/`). Per-request decode
  is **flat 27–29 t/s from C1 through C10** — the MTP-3 draft head sustains under load and
  aggregate scales ~5.1× at C10 — and house @4096 thinking-on is **37/37** (easy 19/19, hard
  18/18, 124.7 s; `suite-glm/`), the arm's first quality battery through the recipe path. One
  stray-stop incident is recorded from window 2: a peer's prefix-grep `sparkrun stop` killed boot2
  2 min post-ready — never stop by parsed id. Boot-1 harvest caveat: the four in-container serve
  logs were lost to a worker-side path bug in the harvest script (containers stopped before a
  successful cp); the head launch log retains the launcher-streamed engine lines, and the perf +
  house receipts above are complete.
The recipe validates (plain) and renders with `-n` on the workstation; it carries one accepted
`unpinned-model-revision` warning, as the lane's other shim recipes do: the engine is handed the
prepared snapshot *path* via `{model}`, so there is no `--revision` for the validator to find
(TensorFold's `serve` has no such flag — it resolves a directory). Two engine knobs the trial ran
(`--parallel 8`, `--max-tokens 32768`, `--vision`) live in the mod, not the recipe, because they are
the upstream launcher's production constants rather than per-launch choices; the mod README inventories
them, and its `RECIPE_ENV` is upstream `scripts/config.sh` at TP=4.

## Harness: the stall rule cannot see this arm (2026-11-08)
**A healthy 3.0bpw boot is indistinguishable from a frozen one to `tools/boot-watchdog.py --stall`.** Measured
on attempt 5 (task `sparkrun_7d9a3a61b33a29e4_7e44b438d751`, `.30`–`.33`, receipt dir
`~/benchmarks/h2h-20261107/glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang/`): `watchdog.log` ends
`WATCHDOG t=2532s verdict=stalled endpoint=down serve_pid=alive io_delta=0 log_delta=0 idle=603s`, then the
watchdog captured the serve log and ran `sparkrun stop` — **7 s before this arm's measured TTR of 2538.9 s**
(§Shipped arm), so the boot was killed before readiness was even due. Three readings taken inside the
reported idle window say the engine was working:

- rank 0 **GPU 96 % util, cgroup CPU 308 %**, container block io **967 MB** (`nvidia-smi`, `docker stats`);
- `/tmp/sparkrun_serve.log` is **1103 B total** and never grows past the launcher banner, and the mod's own
  log is **0 B for the whole boot** — `.cache/sparkrun/runtime-cache/sglang/bertholomus__GLM-5.3-EXL3-3.0bpw-*/modlogs/tensorfold-glm53-3bpw-launcher.log`.
  There is no progress log to measure, so `log_delta=0` is structural, not a symptom;
- the weights stream from the BeeGFS pool rather than a node-local disk, and docker's blkio counters do not
  see that traffic, so `io_delta=0` is structural too.

**Consequence: `--stall` must be raised above this arm's TTR or disabled for it** (or the criterion replaced by
something the arm actually emits — GPU/NVLink counters, or the container's net io), otherwise attempt 6 dies
the same way at ~42 min and the arm never reaches a verdict. Same instrument class as the `serve logs
harvested: 0` under-count: healthy silence is reported as death. Related probe trap: this line's serve process
is `/opt/sglang/bin/tensorfold serve`, so `pgrep -f sglang.launch_server` reads empty on a healthy rank — probe
argv (`ps -eo args | grep -E 'launcher\.py|tensorfold serve'`), never that pattern.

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

## Boot receipt (2026-10-18)

First boot of the recipe as a sparkrun recipe, on `.30`–`.33` (task
`b55c050475ff4b3a_7afff0589a33`, `--transfer-mode local` from the head). Receipts:
`~/benchmarks/tp4-20261018/` — `glm-launch.log`, `glm-serve.log`, `glm-models.json`,
`glm-smoke.json`, `glm-ladder.{yaml,json,csv}`, `smoke_glm.py`.

| fact | value |
|---|---|
| TTR port-open / HTTP-ready / TTFT | **309.637 s** / **309.653 s** / 310.176 s (container start) |
| launch total | 1720.3 s — 163.65 GiB checkpoint + 2.18 GiB drafter download, 490.95 GiB copied to four hosts, image relay 233.9 s |
| image | `…@sha256:eb17e092fa56…` — no node held the pin; the OCI relay fetched 10.6 GiB and imported it on all four (17 layers reused on each receiver). `docker manifest inspect` returns the same single-platform manifest, config `sha256:7f8f1b38…`; the container's label `tf.patches = 7a37454d3238` **equals the recipe's patch hash** |
| `/v1/models` | id **`GLM-5.3-Flash-EXL3`**, `owned_by: tensorfold` (this server's model object carries no `max_model_len`) |
| context / KV pool | `context: 1048576; loaded in 297.8s`; **5,834,752 tokens** at `--parallel 8` ("up to 8 requests decode together, their caches in one pool of 5834752 tokens (each up to 1048576)") — identical to the 2026-10-13 trial |
| memory | rank 0 estimate 52.03 GiB within 90.04 GiB; workers 50.23 GiB within 90.72–91.02 GiB; ranks 1–3 ready in 291.5–291.6 s, following rank 0 |
| smokes | chat **0.53 s** (`17 × 23 = 391.`, finish `stop`, 41 reasoning tokens); tool call **0.67 s** (`get_temperature{"city":"Reykjavik","unit":"c"}`, finish `tool_calls`) |

Ladder (`--skip-run`, same live serve, `benchmarking/concurrency-ladder.yaml`, 5 runs/cell; `±` is
the sample sd of the per-run decode samples — the receipt JSON's own `tg_throughput.std` is the
population sd, 15.87 / 21.48 / 10.14 / 7.55):

| cell | tg t/s | sd (n=5) | per-run range |             pp t/s | e2e TTFT |
|:-----|-------:|---------:|:--------------|-------------------:|---------:|
| C1   |  83.03 |    17.74 | 62.6–111.3    | — (single request) |   992 ms |
| C2   | 102.36 |    24.01 | 75.4–137.0    |               2050 |  1824 ms |
| C5   |  79.49 |    11.34 | 68.7–98.0     |               1401 |  4282 ms |
| C10  |  73.37 |     8.44 | 63.1–85.4     |               1235 |  8428 ms |

**The trial's 98.4 t/s single-stream does not reproduce on the recipe path.** C1 is 83.03, and the
five runs are 111.3, 84.4, 77.6, 79.2, 62.6 — a warm-up ramp, so ex-first it is **76.0 ± 9.3**
(n=4). Same image patch set, different invocation: the trial ran upstream's scripts under a local
tag (`tensorfold-glm53:v0.6.0`). Aggregate tg peaks at C2 and falls with concurrency — the
`--parallel 8` / DFlash2 verify-window shape, not a throughput claim.

**Still unproven on this arm** (do not upgrade these from the trial's record): a quality battery
through the recipe path (the 37/37 house result is the trial's), a second boot's ladder (every cell
here is one boot), and any concurrency beyond 10. Benign deviation, recorded so the next reader does
not chase it: `[4/6] Syncing tuning configs` fails on all four nodes (`RuntimeError: Cannot locate
the installed SGLang package`) — the image is TensorFold, not SGLang, and the hook is non-fatal.

## Boot-verified serving lines

One line each; full operator detail (serve commands, host overrides, receipts) is in
[`attic/glm/AGENTS.md`](../../attic/glm/AGENTS.md).

- **EXL3 3.0bpw / TensorFold, TP=4 (full 753B)** — **BOOT-VERIFIED 2026-10-13** on `.30`–`.33`; repo
  A's `bertholomus/glm-5.3-tensorfold-tp4-4xgb10` scripts over `bertholomus/TensorFold@glm-dsa-tp4`
  (`ddfad35`, TensorFold 0.6.0); **C1 decode 35.7 t/s @ d0 / 35.9 @ d8k**, MTP-3 acceptance 63.4 %.
  Receipts: `~/benchmarks/glm53-exl3-20261013/`.
  The sparkrun recipe for this line, `glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml`, **booted on
  this image 2026-10-18** (c1 31.7 t/s, 100,559-token TTFT 258.4 s — the recipe path, not the
  editable install); the 35.7 / 63.4 % numbers in this bullet remain the external runbook's.
- **GLM-5.3-Flash EXL3 4bpw / TensorFold, TP=2 / TP=3 / TP=4** — **all BOOT-VERIFIED 2026-10-13**;
  `MiaAI-Lab/GLM-5.3-Flash-EXL3-2x-DGX-Sparks-TensorFold` launcher (`main` `3fd60df`, `tp4` `d220030`),
  checkpoint `Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold@078455ff`, drafter
  `incoai/GLM-5.3-Flash-DFlash2@bf582e4e`; TP=4 **C1 decode 98.4 t/s @ d0 / 99.4 @ d8k**, DFlash2
  acceptance 76.6 %, quality 37/37 on the house battery. Receipts:
  `~/benchmarks/glm53-flash-exl3-tp4-trial-20261013/` (TP=2/TP=3 siblings). The **TP=4 line is now the
  [shipped arm](#shipped-arm)** (the same engine image, checkpoint and drafter, launched by sparkrun),
  and its **98.4 t/s does not reproduce on the recipe path** — 83.0, or 76.0 ex-warm-up; see
  [Boot receipt](#boot-receipt-2026-10-18). TP=2/TP=3 stay runbooks — they are external script
  launchers, and the 2-/3-Spark topologies are not what this 4-node registry targets.
- **Flash NVFP4 / vLLM** — **ARCHIVED 2026-10-13**, proven-negative on the pinned public image; see
  [`attic/glm/ARMS-MANIFEST.md`](../../attic/glm/ARMS-MANIFEST.md).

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
| **3.0bpw engine image** | `ghcr.io/littlecedar/littlecedar-sglang:tensorfold-glm53-0.6.0-ddfad35@sha256:dea76115…` | the 3.0bpw recipe's `container:` pin (read back from the recipe, 2026-10-29; the earlier `25bb6806…` build is superseded) |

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

## The 2026-11-08 second boot was stopped by the watchdog, not by the engine

Attempt 5 of the 753B second boot ended at t=2532 s, **7 s before this arm's documented 2538.9 s
TTR**, with the serve pid still alive: the watchdog's own log reads `verdict=stalled`,
`serve_pid=alive`, `mem_delta=-598016`, `idle=603s`, then `WATCHDOG: sparkrun stop 7d9a…`. The
serve's death is that stop, not an engine crash. Cause: `tools/boot-watchdog.py:493` resets
`last_progress` on **io and log only** (`if ok or delta > 0 or log_delta > 0:`), while the same
file's docstring (:224-232) names container memory as the third signal for exactly the
`io_delta=0, log_delta=0` mmap-load signature. The mem_delta series on this boot was never flat
(t=2330 −90,214,400; t=2405 +1,028,096; t=2457 +1,298,432; t=2468 −1,372,160; t=2500 +548,864;
t=2510 +348,160; t=2521 +12,288) and is never consulted. The 1103 B watchdog capture holds no
error line — it stops after the boot banner. Fix the progress test (count container memory) before
another 753B boot; a `stalled` verdict with a live pid and a moving mem_delta is a watchdog false
stop, not a wedged context. Also fix the capture order: `docker logs` answered `no such object`
because the container was removed before the capture, losing the final stdout.

## Attic index

Everything below lives in [`attic/glm/`](../../attic/glm/) and answers a question the lane README no
longer carries. Nothing in it is served by the registry.

| File | What it holds | Question it answers |
|---|---|---|
| [`ARMS-MANIFEST.md`](../../attic/glm/ARMS-MANIFEST.md) | Provenance table for the one archived arm (`glm-5.3-flash-nvfp4-dflash-vllm.yaml`), the owner decision, and the "do not re-add" rule | Why was the Flash NVFP4 recipe archived, and what would it take to revive it? |
| [`AGENTS.md`](../../attic/glm/AGENTS.md) | Runbook notes for the boot-verified serving lines (serve commands, host overrides, topologies, metrics, receipts) + the moved revision pins | How do I re-run a GLM-5.3 serving line on this cluster, and which Hub revisions does each pin? |
| [`GLM-5.3-RECOMMENDATIONS.md`](../../attic/glm/GLM-5.3-RECOMMENDATIONS.md) | Research: the two model lines, four checkpoints, topology arithmetic, engines/spec-decode, two concrete serving configs, licensing map, platform risks, sources | Which GLM-5.3 checkpoint/engine/node-count should a future GLM recipe be built from, and why? |
| [`glm-5.3-flash-nvfp4-dflash-vllm.yaml`](../../attic/glm/glm-5.3-flash-nvfp4-dflash-vllm.yaml) | The archived vLLM arm itself (repo B's runtime-formula.json, image- and checkpoint-pinned) | What did the archived recipe actually configure? |

**Row values are the 2026-12-13 paired remeasure (revision `76c0b517`), same measurement class as the 2026-11-08 window control — not the pre-2026-11-08 first-boot ladder.** ABBA pair against the pinned `078455ff` baseline on the same image digest, 4 Sparks, TP=4, 10 samples per cell across 2 legs: C1 **97.5** / C2 **118.9** / C5 **95.9** / C10 **87.2** t/s, versus 96.1 / 110.4 / 93.7 / 86.5 t/s for the same-regime baseline — parity, every cell equal or faster. The apparent 83.0/102.4/79.5/73.4 → 97.5/118.9/95.9/87.2 uplift is a class change, **not a speedup**: those older numbers are the pre-2026-11-08 first boot, and the new values reproduce the 2026-11-08 window shipped control (103.25±5.46 / 109.41±31.29 / 94.18±2.62 / 86.65±1.31; boot2 105.90 / 120.46 / 96.80 / 86.87). Per §Instrumentation and comparability, do not compare these values with pre-2026-11-08 baselines.

TTR **157.1 s** on the paired boot; a separate standalone boot of the same revision measured 337.0 s, so cold-boot TTR still ranges 157–337 s and the 2026-10-18 figure (309.6 s) was a colder first boot. Quality through the recipe path: BFCL 2/2, contract 2/2, hard 2/2, needle 2/2 (2k and 8k), house **3/4** (the `house_hard_mod` miss is identical to the baseline); the trial's 37/37 house figure is still not reproduced on the recipe path. `oom_verdict: clean`.

**Supersedes two stale caveats:** the root README note that the 4bpw row is "a first boot and its quality battery is still unproven" is falsified — these receipts are a second measured boot with a complete quality battery — and the lane's "Still unproven" list drops both "a quality battery through the recipe path" and "a second boot's ladder"; only **concurrency beyond C10** remains unmeasured on this arm. The revision bump changes only `LICENSE`, `LICENSE-GLM-5.3-Flash`, and `README.md` in the model repo — no weight files — so parity is the expected result; license terms for the new revision are unconfirmed (`license_status: unknown`) and need reconciliation with the lane's MIT / CC BY-NC-ND map. Receipts: `rcpt-b1a9cabbd993` (pair) and `rcpt-672a201eddfd` (standalone).
