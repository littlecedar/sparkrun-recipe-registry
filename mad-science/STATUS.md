# Board
_Generated 2026-12-02 12:21 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-02T17:21:04Z`–`2026-12-02T17:21:06Z` (each node's own `date -u`) on the base census `2026-12-02T17:14:45Z`, **0 h 6 min 19 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `ab8f81cc…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`ab8f81cc193ba795b358ab618f589d0f1ad825fd287c3c3efde25eef4e4fc0ce`** read locally: **279 tasks: 257 done, 12 queued, 10 blocked, 0 running — 22 open**; the head clone reads **`97fc9c54…`**, **differs** |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-02T17:21:07Z`) |
| campaign | `sparkrun-campaign` — active, no lease | head user unit `sparkrun-campaign` reads **`active`** / **`running`** (`MainPID` **2,218,659**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-02T17:21:04Z`–`2026-12-02T17:21:06Z`) written to `2026-12-02T172104Z.json` and composed on the base census `2026-12-02T17:14:45Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`ab8f81cc…`**, and the landed rows from `git log` over the 24 h before this census |
| .30 | **live containers** — 1 running, research accounting | `2026-12-02T17:21:04Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **767,977,345,024 B avail** (-9,654,272, fell) · **3,059,053,473,792 B used** (+9,654,272, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **570,055 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **61,974,032 kB** (-60,706,920), `Cached` **58,363,720 kB** (-329,200), `AnonPages` **871,192 kB** (+342,316)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **11** in-window `exec`, oldest `2026-12-02T09:10:47.369469255-05:00 container exec_start: ba`, newest `2026-12-02T12:20:52.798249800-05:00 container exec_start: ba` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-02T17:21:05Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **835,477,499,904 B avail** (-160,309,248, fell) · **2,991,553,318,912 B used** (+160,309,248, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **235,055 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,061,768 kB** (+860), `Cached` **9,726,964 kB** (+157,792), `AnonPages` **223,080 kB** (+852)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-02T10:48:06.538675843-05:00 container attach 876d073`, newest `2026-12-02T11:38:01.033605455-05:00 container destroy efa35e` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-02T17:21:05Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **908,896,940,032 B avail** (-168,693,760, fell) · **2,918,133,764,096 B used** (+168,693,760, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **235,115 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,159,724 kB** (+9,916), `Cached` **17,826,500 kB** (+157,572), `AnonPages` **199,884 kB** (-1,004)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-02T10:55:14.026034904-05:00 container exec_create: s`, newest `2026-12-02T11:41:32.878184659-05:00 container destroy a68598` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-02T17:21:06Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **802,130,038,784 B avail** (-160,350,208, fell) · **3,024,900,665,344 B used** (+160,350,208, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **235,116 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,166,308 kB** (-1,112), `Cached` **13,823,136 kB** (+156,960), `AnonPages` **199,272 kB** (-1,820)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-02T04:19:53.715705860-05:00 container exec_start: sh`, newest `2026-12-02T11:45:18.883609571-05:00 container destroy 45b4a2` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-02T17:21:06Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **648,261,693,440 B avail** (-393,216, fell) · **3,178,769,125,376 B used** (+393,216, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **235,118 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,155,492 kB** (-24,092), `Cached` **13,372,864 kB** (+1,072), `AnonPages` **213,996 kB** (-408)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-02T10:54:39.222065289-05:00 container exec_start: sh`, newest `2026-12-02T11:35:12.889434502-05:00 container destroy 1397f1` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-02T17:21:06Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **776,749,735,936 B avail** (-160,022,528, fell) · **3,050,281,082,880 B used** (+160,022,528, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **570,074 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,357,672 kB** (+7,928), `Cached` **19,263,944 kB** (+158,672), `AnonPages` **156,352 kB** (-2,452)<br>ring **278** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-02T10:37:40.666297780-05:00 container exec_die 804e6`, newest `2026-12-02T12:11:53.421208224-05:00 container exec_die 804e6` |

**⚠ fleet: 4 idle of 6 · 12 queued**

## Work Queue
```mermaid
flowchart LR
  %% 10 blocked, 0 backlogged, 0 researching, 0 authoring, 10 blocker edge(s), 12 drained by fleet campaign (queue mode) (4), session director (8)
  r1["fleet campaign (queue mode) · drains 4"]
  r2["session director · drains 8"]
  t1["b12x-engine-bump-pillow · queued"]
  t2["bailing-nextn-draft-init · queued"]
  t3["embed-mistral-multimodal-embed-1b · queued"]
  t4["embed-skill-venus-0.6b · queued"]
  t5["explore-kolibri-1.1-fp8 · blocked"]
  t6["inkling-2-mini-pi-lora · queued"]
  t7["kolibri-sm121-sparse-kernels · queued"]
  t8["ling-3.2-air-tp4 · blocked"]
  t9["ling-lingsante-3.1-flash-mxfp4 · blocked"]
  t10["lingsante-humming-graph-capture · queued"]
  t11["mt-hy-mt3-30b-a3b · queued"]
  t12["picom-census-checkpoint-retention · blocked"]
  t13["picom-census-dsml-loopguard · blocked"]
  t14["picom-census-end-early · blocked"]
  t15["picom-census-engram-io-wq · blocked"]
  t16["picom-census-image-prefix · blocked"]
  t17["picom-census-interleave · blocked"]
  t18["picom-census-memory-growth · blocked"]
  t19["picom-upstream-census · queued"]
  t20["pin-cve-b-sglang · queued"]
  t21["pin-cve-c-vllm · queued"]
  t22["pin-cve-d-rebuilds · queued"]
  t2 --> t8
  t7 --> t5
  t10 --> t9
  t19 --> t12
  t19 --> t13
  t19 --> t14
  t19 --> t15
  t19 --> t16
  t19 --> t17
  t19 --> t18
  r1 -.-> t3
  r1 -.-> t4
  r1 -.-> t6
  r1 -.-> t11
  r2 -.-> t1
  r2 -.-> t2
  r2 -.-> t7
  r2 -.-> t10
  r2 -.-> t19
  r2 -.-> t20
  r2 -.-> t21
  r2 -.-> t22
  classDef no-recorded-edge stroke-dasharray: 4 3
```

| job | node cost | blockers | holds | status | summary |
|---|---|---|---|---|---|
| `picom-upstream-census` — Picom upstream census: re-read tags, PRs and issues and refresh the disposition table | — | — | picom-census-interleave, picom-census-checkpoint-retention, picom-census-image-prefix, picom-census-dsml-loopguard, picom-census-engram-io-wq, picom-census-memory-growth, picom-census-end-early | `queued` · rank | Queued standing monitor (event-triggered): the 2026-12-02 check fired on PR #51 and #22/#24 closing into #28; all skipped, no new tag, main still 922dddb1, no issue activity, no deferral reopened. |
| `picom-census-image-prefix` — Picom: measure engine image-prefix reuse before building the #9/#41 patch | quartet | picom-upstream-census | — | `blocked` · blocker | Blocked on picom-upstream-census: the #9/#41 image-prefix question needs one pin boot — two identical image+text turns, then a one-pixel change — reading the prefix-hit figure from event=stats before any build. |
| `picom-census-checkpoint-retention` — Picom: audit the 13 checkpoint-retention patches against our launcher before adopting any | — | picom-upstream-census | — | `blocked` · blocker | Blocked on picom-upstream-census: a ~2 h read-only audit of the 13 retention patches (#21-#34) against recipes/ds4/mods/aneda-launcher/launch.sh is pending — we own restarts and front.table survives, so most may have no user. |
| `picom-census-end-early` — Picom: re-read DSGB10_END_EARLY at the next tag, then one boot with the knob on | quartet | picom-upstream-census | — | `blocked` · blocker | Blocked on picom-upstream-census: DSGB10_END_EARLY (commit 147a984) must be re-read at the next tag, then one boot with the knob on plus a C16 cell and the greedy set decides it; no build now. |
| `picom-census-engram-io-wq` — Picom: trial Engram io-wq (#37) once the io_uring machine change is acceptable | quartet | picom-upstream-census | — | `blocked` · blocker | Blocked on picom-upstream-census and on the io_uring machine change being acceptable: one boot with enable-io-uring.py applied to the fleet daemons (reverted after) plus a C1/C16 cell decides #37. |
| `picom-census-memory-growth` — Picom: measure per-rank memory growth under repeats against v2's 4 GiB cache cap | quartet | picom-upstream-census | — | `blocked` · blocker | Blocked on picom-upstream-census: one boot — a 1M-token prompt then repeats, sampling each rank's MemAvailable every 5 s — tests whether per-rank memory plateaus inside v2's 4 GiB n-gram cap or climbs unbounded. |
| `picom-census-dsml-loopguard` — Picom: apply-check the DSML/LoopGuard patches, then boot the malformed-DSML fixture after #7 | quartet | picom-upstream-census | — | `blocked` · blocker | Blocked on picom-upstream-census: a zero-boot git apply --check of the DSML/LoopGuard patches can run now, but the deciding build and boot with the malformed-DSML fixture wait on #7's replacement. |
| `picom-census-interleave` — Picom: decide whether interleaving prefill with decode helps a running decode | quartet | picom-upstream-census | — | `blocked` · blocker | Blocked on picom-upstream-census: one build plus one boot (5 runs) decides whether a 131,072-token cold prefill issued during a C1 decode helps the running decode or only the waiter, against the pin's same cell. |
| `bailing-nextn-draft-init` — Ling-3.2-air: NEXTN draft init calls get_embed_and_head missing on the VL class | — | — | ling-3.2-air-tp4 | `queued` · rank | Queued: the vendor tree drafts this checkpoint as a second full VL model (1074+333 tensors loaded twice), so an accessor shim only exposes the next failure — it needs a VL->NextN draft path, and ling-3.2-air serves without NEXTN. |
| `kolibri-sm121-sparse-kernels` — Kolibri-1.1: vendor sparse-attention kernels reject sm_121 (GB10) | — | — | explore-kolibri-1.1-fp8 | `queued` · rank | Queued, needs upstream: the sm_121 refusal is a hard ValueError at aleph_alpha_inference/model/vllm_model.py:255 (:294 at init), no flag; the non-Blackwell mma.sync branch and FA4's SM80-class forward exist but only SM90 was validated. |
| `lingsante-humming-graph-capture` — LingSante-3.1: Humming decode CUDA graph capture fails shape check (32 != 448) | — | — | ling-lingsante-3.1-flash-mxfp4 | `queued` · rank | Queued: capture and eager both fail the Humming row check at 8x4 rows, the draft width (32!=448 in capture, 32!=48 on a 6-token prefill); a 16-row ceiling is a no-op, so next is --speculative-algorithm off or a vendor fix. |
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | `queued` · rank | — Census mad-science/MODEL-CENSUS-20261201.md §6. Fine-tune of Qwen/Qwen3-Embedding-0.6B, 595,776,512 params F32 (2,394,589,855 B repo), 1,024-dim, apache-2.0. Same qwen3 pooling architecture as recipes/embed/qwen3-embedding-0.6b-vllm-b12x.ya… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/embed-skill-venus-embedding-0.6b-vllm-boot2/; head:~/benchmarks/idle-fill-20261202/skill-venus-embedding-0.6b-vllm/` |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | `queued` · rank | — Census mad-science/MODEL-CENSUS-20261201.md §3. PEFT LoRA (53,507,400 B, plus an identical vllm/ copy) on thinkingmachines/Inkling-2-Mini; apache-2.0; the card reports +12.7 points on Terminal-Bench 2.1 at a 1 h budget. Two routes: vLLM --e… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/inkling-2-mini-pi-adapted-lora-boot2/; head:~/benchmarks/idle-fill-20261202/inkling-2-mini-pi-adapted-lora/` |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | `queued` · rank | — Census mad-science/MODEL-CENSUS-20261201.md §4. 30,064,725,888 params, 48 layers, 128 experts top-8, configured 262,144 context (the card recommends max_context 8192 per call), 60,144,285,893 B BF16, apache-2.0. Both engines carry the archi… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/hy-mt3-30b-a3b-mt-q4km-llamacpp-boot2/` |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | `queued` · rank | — Census mad-science/MODEL-CENSUS-20261201.md §2. 1.24B-param dual encoder (ViT 409M + spatio-temporal 50M + text 783M), 1,024-dim, 2,500,481,719 B, apache-2.0. model_type mistral_contrastive with custom modeling code; vLLM and SGLang carry n… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/embed-mistral-multimodal-embed-1b-transformers-boot2/` |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | bailing-nextn-draft-init | — | `blocked` · blocker | Blocked on bailing-nextn-draft-init: NEXTN-off boots weights (306 s) and a 3.92M-token KV, then dies in warmup on text_config.image_patch_token missing at bailing_mrope.py:219; next is a config override or text-only serving. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | kolibri-sm121-sparse-kernels | — | `blocked` · blocker | Blocked on kolibri-sm121-sparse-kernels: static read ends in the same hard ValueError (model/vllm_model.py:255, called at init :294), with no dense fallback and no flag — config forces FLASH_ATTN v4 — so the build waits on upstream. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | lingsante-humming-graph-capture | — | `blocked` · blocker | Blocked on lingsante-humming-graph-capture: both cheap escapes measured dead — a 16-row capture ceiling is a no-op and graphs-off reaches READY but the first request dies in eager on the same Humming check (32!=48). |
| `b12x-engine-bump-pillow` — Bump the b12x engine: the cf5a2a53 base carries Pillow 12.3.0 (Oct-15) and needs a deliberate vLLM/engine bump with its own A/B | single | — | — | `queued` · rank | Queued: the nine b12x arms are back on the live cf5a2a53 pin, which still carries Pillow 12.3.0 from the Oct-15 base; a deliberate engine bump, probed and A/B'd with receipts, is owed before these pins move again. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | `queued` · rank | Queued: v0.33.0 10/10 handled (8 media PASS, idol UNPROVEN on its data gate); eugr-nightly 1 FAIL on a dropped mod (fix-qwen3-next-autoround); b12x reverted to cf5a2a53, so its 7 PASSes are stale. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | `queued` · rank | Queued: every dev-cu13 arm now boot-proven, including pi-LoRA with request-time adapter selection; minimax H3's 'break' was a help-only false positive and it serves t2va; pi-LoRA's 262k claim is falsified (KV 155,027 tokens). |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | `queued` · rank | Queued: 2 of 9 phase-D rebuilds landed — aneda 2.1.3 (tokio 1.53.3, quartet READY 42 s) and picom (ds41f-22a39ac, READY 119 s), both stopped clean; the llama.cpp, dsv41 chain, glm53, kolibri and decision2 builds remain. |

## Completed Work
Window: commits since `2026-12-01T17:21:04Z` — the 24 h before this census, newest first.

| time ET | commit | one clause |
|---|---|---|
| 12-02 12:14 | `8d4eecb8` | Refresh the status board: a 2026-12-02T171444Z census |
| 12-02 12:14 | `79f45e16` | Keep the stated suite total in step with the two new board tests |
| 12-02 12:12 | `34f14037` | Refresh the status board: a 2026-12-02T171235Z census |
| 12-02 12:09 | `8cfd270c` | Warn the board when authored arms are fewer than claimable hosts |
| 12-02 12:05 | `25dbcf7c` | Hold the tracked-recipe gate to rows that can boot, not to history |
| 12-02 12:02 | `fcdcb621` | Fire the board tick on a register change, not only on the twelve-minute timer |
| 12-02 11:47 | `419af339` | Record four idle-fill boots: three cybersec arms and the clef repin |
| 12-02 11:44 | `9046d50d` | Say fleet-fence writes through the campaign ledger, not itself |
| 12-02 11:43 | `ee9262c1` | Write fleet fences through the campaign ledger, not a second writer |
| 12-02 11:24 | `ad8c24f3` | Refresh the status board: a 2026-12-02T162401Z census |
| 12-02 11:14 | `d2770ef5` | Say the campaign supervisor is live, with its host gates named |
| 12-02 11:13 | `5a50bb4a` | Measure the Skill-Venus embed and Inkling pi-LoRA arms on idle .31/.33 |
| 12-02 11:12 | `2a0dfc60` | Refresh the status board: a 2026-12-02T161202Z census |
| 12-02 11:10 | `6ccf98cf` | Say where the live supervisor's preflight lives while it holds the lock |
| 12-02 11:05 | `47202594` | Correct the live-pin TP=2 note: rank 1 never took the sampling path |
| 12-02 11:05 | `3f3f5b30` | Document the nine-state register and the preparation gate |
| 12-02 11:02 | `4edc6c5d` | Record the live-pin b12x TP=2 pair PASS after the warm-cache boot |
| 12-02 11:01 | `43dc1b28` | Add fleet-fence: declare, release, list and check fleet node fences |
| 12-02 11:00 | `d68fa422` | Refresh the status board: a 2026-12-02T160000Z census |
| 12-02 10:58 | `d6a4baea` | Run the fleet supervisor from the register, not a dead manifest |
| 12-02 10:49 | `bfca979e` | Derive the board's fleet, job and preparation state from the census |
| 12-02 10:48 | `840cbf36` | Refresh the status board: a 2026-12-02T154801Z census |
| 12-02 10:36 | `993a407c` | Record the assignment window and the literal job id in the dispatchers |
| 12-02 10:36 | `712a0eca` | Refresh the status board: a 2026-12-02T153601Z census |
| 12-02 10:24 | `4e42ebd1` | Refresh the status board: a 2026-12-02T152402Z census |
| 12-02 10:12 | `bb2a9eb1` | Refresh the status board: a 2026-12-02T151200Z census |
| 12-02 10:10 | `e97eb07c` | Add backlogged, researching and authoring to the task queue |
| 12-02 10:05 | `1bc8173c` | Refresh the status board: a 2026-12-02T150509Z census |
| 12-02 09:48 | `d3c17ada` | Refresh the status board: a 2026-12-02T144800Z census |
| 12-02 08:48 | `784edf08` | Refresh the status board: a 2026-12-02T134801Z census |
| 12-02 07:48 | `cc5ad559` | Refresh the status board: a 2026-12-02T124800Z census |
| 12-02 06:48 | `0d9624f8` | Refresh the status board: a 2026-12-02T114801Z census |
| 12-02 05:48 | `1c7a3bff` | Refresh the status board: a 2026-12-02T104800Z census |
| 12-02 04:53 | `a9d5155b` | Re-boot the seven b12x single-node arms on the restored cf5a2a53 pin |
| 12-02 04:48 | `fad65d76` | Refresh the status board: a 2026-12-02T094800Z census |
| 12-02 04:12 | `da6fe3d4` | Refresh the status board: a 2026-12-02T091201Z census |
| 12-02 04:00 | `932af5ad` | Refresh the status board: a 2026-12-02T090000Z census |
| 12-02 03:58 | `490af975` | Record the zz TP=2 failure and the cold-boot budget |
| 12-02 03:48 | `d1703170` | Close out the 2026-12-02 session with the b12x pin reversal and engine gates |
| 12-02 03:48 | `399eeb5b` | Refresh the status board: a 2026-12-02T084802Z census |
| 12-02 03:45 | `afd83523` | Tighten board heartbeat gate to 48 minutes so hourly publishes have headroom |
| 12-02 03:44 | `43fc0f6b` | Return the nine b12x arms to the live cf5a2a53 pin |
| 12-02 02:38 | `e1c42f71` | Vendor the Qwen3-Next AutoRound router mod and boot the coder arm |
| 12-02 02:36 | `56616890` | Refresh the status board: a 2026-12-02T073600Z census |
| 12-02 02:32 | `a9c84a40` | Move the nine b12x recipes to the verified arm64 rebuild |
| 12-02 02:24 | `323e0cee` | Call RightNow a config wrapper and pin its base to the pool's revision |
| 12-02 02:14 | `7971dda4` | Use the final spec-decode counters for the RightNow accept length |
| 12-02 02:14 | `06cc10fd` | Use node shorthand instead of raw cluster addresses in the boot-prove section |
| 12-02 02:12 | `0287242e` | Boot the RightNow dflash arm and prove the PI LoRA composes in the same process |
| 12-02 02:12 | `be381ff4` | Boot-prove the six eugr-nightly arms: four pass, one blocked by a removed mod |
| 12-02 02:12 | `bb57f09e` | Refresh the status board: a 2026-12-02T071200Z census |
| 12-02 02:02 | `7c05b520` | Gather every Inkling arm into the lane and add the RightNow DFlash2 route |
| 12-02 02:00 | `2e126aca` | Refresh the status board: a 2026-12-02T070000Z census |
| 12-02 01:39 | `f4765c7d` | Boot the idol 3DGS arm on the DINOv3 mirror and fix its boot defects |
| 12-02 01:36 | `3c72e6a5` | Refresh the status board: a 2026-12-02T063601Z census |
| 12-02 01:12 | `e4d00515` | Refresh the status board: a 2026-12-02T061200Z census |
| 12-02 01:08 | `53cc66aa` | Block Ling-3.2-air after the NEXTN-off boot dies in warmup |
| 12-02 01:02 | `c54015a7` | Refresh the status board: a 2026-12-02T060231Z census |
| 12-02 00:48 | `23c299d5` | Refresh the status board: a 2026-12-02T054802Z census |
| 12-02 00:42 | `f8db026e` | Record the minimax H3 boot on SGLang 1.0: one real t2va clip |
| 12-02 00:12 | `3f9115dc` | Refresh the status board: a 2026-12-02T051201Z census |
| 12-02 00:05 | `60097a98` | Record Ling-3.2-air's next gate: the mrope builder has no image_patch_token |
| 12-02 00:02 | `52fda102` | Finish the re-taken strict snapshot: 127 recipes, 72 finding rows |
| 12-02 00:00 | `f0a77996` | Refresh the status board: a 2026-12-02T050000Z census |
| 12-01 23:58 | `57414158` | Add the LingSante decode-graphs-off variant that still cannot serve |
| 12-01 23:58 | `812457c4` | Boot Ling-3.2-air without NEXTN: the pinned tree drafts a duplicate VL model |
| 12-01 23:48 | `709b2aa5` | Refresh the status board: a 2026-12-02T044800Z census |
| 12-01 23:40 | `6cca16de` | Rewrite the minimax H3 arm for SGLang 1.0 and correct its audit row |
| 12-01 23:35 | `1a813229` | Refresh the status board: a 2026-12-02T043501Z census |
| 12-01 23:34 | `e5e83bd4` | Publish the board only when the register moves or an hour has passed |
| 12-01 23:24 | `7de6c258` | Refresh the status board: a 2026-12-02T042402Z census |
| 12-01 23:19 | `373f4ced` | Warn that hf download --local-dir is not an offline cache probe |
| 12-01 23:19 | `150b8ed7` | Confirm the ornith fork's free-string flags in the image's own source |
| 12-01 23:18 | `2a06bb36` | Stage the DINOv3 mirror in the pool and gate the idol arm on it |
| 12-01 23:17 | `ca2b2fd0` | Record the ornith 397B read-only half: 21/21 flags defined, boot needs 4 ranks |
| 12-01 23:12 | `2797d32f` | Record the Kolibri sm_121 refusal as a hard vendor ValueError |
| 12-01 23:12 | `4f632664` | Refresh the status board: a 2026-12-02T041202Z census |
| 12-01 23:09 | `8c7b66bb` | Record the 2026-12-02 Picom upstream census pass |
| 12-01 23:04 | `b2c84798` | Refresh the status board: a 2026-12-02T040444Z census |
| 12-01 23:01 | `c7ad1178` | Record the LoRA boot: it serves and selects, but 262k does not fit |
| 12-01 23:00 | `4e21f29c` | Refresh the status board: a 2026-12-02T040000Z census |
| 12-01 22:48 | `19b1f444` | Refresh the status board: a 2026-12-02T034801Z census |
| 12-01 22:43 | `9c515e98` | Boot the two fastsafetensors-blocked SGLang arms; both match the upstream form |
| 12-01 22:36 | `65cb84f5` | Refresh the status board: a 2026-12-02T033601Z census |
| 12-01 22:29 | `f8c6bf96` | say what actually blocks the three built arms now the packages pull |
| 12-01 22:29 | `31b56ffc` | Refresh the status board: a 2026-12-02T032902Z census |
| 12-01 22:28 | `11cda93a` | drop the stale duplicate register lines the two selective commits left behind |
| 12-01 22:27 | `b32234d2` | Boot-prove the media arms and Laguna TP=2; fix the Qwen flashinfer cache |
| 12-01 22:27 | `217d460a` | mark the GHCR visibility ask done now that all three packages are public |
| 12-01 22:27 | `9868de69` | drop the three GHCR holds now that the packages resolve anonymously |
| 12-01 22:24 | `fc58e9a9` | Refresh the status board: a 2026-12-02T032401Z census |
| 12-01 22:12 | `020648c3` | Refresh the status board: a 2026-12-02T031201Z census |
| 12-01 22:03 | `a53a329d` | Refresh the status board: a 2026-12-02T030311Z census |
| 12-01 22:00 | `6059a341` | Refresh the status board: a 2026-12-02T030000Z census |
| 12-01 21:48 | `3a80e3a3` | Refresh the status board: a 2026-12-02T024800Z census |
| 12-01 21:36 | `9d111503` | Refresh the status board: a 2026-12-02T023601Z census |
| 12-01 21:24 | `e4b49841` | Refresh the status board: a 2026-12-02T022401Z census |
| 12-01 21:21 | `54435c4a` | Point the GHCR visibility ask at ViBoard thread t94 with full URLs |
| 12-01 21:17 | `5746f29d` | Correct the stated suite total to one line per count |
| 12-01 21:16 | `d0e17c5e` | State the suite total the new fastsafetensors gate tests discover |
| 12-01 21:16 | `fdd54002` | Accept the upstream device fix in the fastsafetensors TP=2 post-patch gate |
| 12-01 21:12 | `13034461` | Refresh the status board: a 2026-12-02T021202Z census |
| 12-01 21:07 | `488fe55b` | Drop the dead python 3.12-slim hold the sweep now reports as stale |
| 12-01 21:05 | `9a8e1034` | Declare the three internal ghcr images as accepted sweep holds |
| 12-01 21:02 | `c29c46d0` | Read a window lock with no window-end= as open-ended, not unparseable |
| 12-01 21:00 | `259b08ed` | Refresh the status board: a 2026-12-02T020000Z census |
| 12-01 20:51 | `efc669c3` | Land the three gated images with their pins, boot verdicts and register rows |
| 12-01 20:48 | `b984d4bc` | Refresh the status board: a 2026-12-02T014802Z census |
| 12-01 20:36 | `a3f51721` | Refresh the status board: a 2026-12-02T013600Z census |
| 12-01 20:24 | `53f7b2ba` | Refresh the status board: a 2026-12-02T012401Z census |
| 12-01 20:12 | `b81c0db9` | Refresh the status board: a 2026-12-02T011201Z census |
| 12-01 20:00 | `e296987b` | Refresh the status board: a 2026-12-02T010000Z census |
| 12-01 19:48 | `033ec615` | Refresh the status board: a 2026-12-02T004800Z census |
| 12-01 19:36 | `8345b722` | Refresh the status board: a 2026-12-02T003600Z census |
| 12-01 19:24 | `5cfef15e` | Refresh the status board: a 2026-12-02T002400Z census |
| 12-01 19:12 | `ca946788` | Refresh the status board: a 2026-12-02T001201Z census |
| 12-01 19:01 | `b0aaaec5` | Refresh the status board: a 2026-12-02T000135Z census |
| 12-01 19:00 | `4b4ec26b` | Refresh the status board: a 2026-12-02T000000Z census |
| 12-01 18:48 | `517b9e6d` | Refresh the status board: a 2026-12-01T234802Z census |
| 12-01 18:36 | `8e9f21ff` | Refresh the status board: a 2026-12-01T233600Z census |
| 12-01 18:27 | `379b2537` | Record the partial pin/CVE boot sweep and the dev-cu13 mod gate |
| 12-01 18:24 | `61589442` | Refresh the status board: a 2026-12-01T232401Z census |
| 12-01 18:18 | `cf90ccbc` | Fix the stated suite total the partial commit doubled |
| 12-01 18:17 | `f5acff1e` | Accept the upstream device fix when the fastsafetensors anchor is gone |
| 12-01 18:12 | `d95b9a65` | Refresh the status board: a 2026-12-01T231201Z census |
| 12-01 18:00 | `655fd48c` | Refresh the status board: a 2026-12-01T230000Z census |
| 12-01 17:48 | `c726f612` | Refresh the status board: a 2026-12-01T224802Z census |
| 12-01 17:36 | `ab7fb0de` | Refresh the status board: a 2026-12-01T223600Z census |
| 12-01 17:24 | `ca6819e4` | Refresh the status board: a 2026-12-01T222400Z census |
| 12-01 17:12 | `83712c0b` | Refresh the status board: a 2026-12-01T221201Z census |
| 12-01 17:05 | `a9e96109` | Refresh the status board: a 2026-12-01T220532Z census |
| 12-01 17:05 | `8d39a91c` | Stage five model bodies and boot four arms; ling dies on torchcodec |
| 12-01 17:01 | `4c954783` | Refresh the status board: a 2026-12-01T220057Z census |
| 12-01 17:00 | `609b56a5` | Refresh the status board: a 2026-12-01T220000Z census |
| 12-01 16:48 | `1aae725f` | Refresh the status board: a 2026-12-01T214802Z census |
| 12-01 16:36 | `1ba58483` | Refresh the status board: a 2026-12-01T213602Z census |
| 12-01 16:35 | `78824d87` | Record the seven model-arm boots: two build-gated, five dead on absent bodies |
| 12-01 16:31 | `77dfd4cd` | Refresh the status board: a 2026-12-01T213130Z census |
| 12-01 16:24 | `cce65a7b` | Refresh the status board: a 2026-12-01T212401Z census |
| 12-01 16:15 | `15a30c82` | Boot-prove the phase B/C pin moves and record nine per-arm receipts |
| 12-01 15:36 | `a27305fc` | Record the aneda and picom rebuilds in the audit and the queue |
| 12-01 15:36 | `6ed33f4d` | Refresh the status board: a 2026-12-01T203600Z census |
| 12-01 15:11 | `47c5dfc1` | Pin picom on the CUDA 13.5 rebuild |
| 12-01 15:07 | `1e24b83b` | Pin aneda 2.1.3 on the CUDA 13.5 rebuild |
| 12-01 15:02 | `dddb9722` | Rebuild aneda and picom on CUDA 13.5 with tokio 1.53.3 |
| 12-01 15:01 | `1a8ebe04` | Refresh the status board: a 2026-12-01T200117Z census |
| 12-01 15:00 | `8ed19202` | Refresh the status board: a 2026-12-01T200000Z census |
| 12-01 14:56 | `b9a57c1d` | Drop the superseded queue lines the retarget commit doubled |
| 12-01 14:55 | `8f2603be` | Retarget the FP4-KV adapter's block-verify builder to the tree's symbol |
| 12-01 14:39 | `23d97650` | Measure the FP-4 KV acceptance: rows priced, long-prompt decode crashes |
| 12-01 14:36 | `eb59ef6b` | Refresh the status board: a 2026-12-01T193600Z census |
| 12-01 14:21 | `3278aa04` | Mark the Kolibri arm uninstrumented until its plugin flags are read |
| 12-01 14:12 | `b282e9ee` | Restate the tracked recipe count at 126 after the census arms |
| 12-01 14:12 | `a4e72ab2` | Author seven model-census arms across explore, embed and inkling |
| 12-01 13:56 | `08ba5665` | Use documentation addresses in the claim tool's fixtures and restate the suite total |
| 12-01 13:55 | `9cc35bb6` | Release sparkrun claims whose owning process has exited |
| 12-01 13:12 | `2dfa2f0b` | Refresh the status board: a 2026-12-01T181201Z census |
| 12-01 13:10 | `79d943c5` | Clear the stale done->queued hold on ds4-fp4-kv-layout-sm121-port |
