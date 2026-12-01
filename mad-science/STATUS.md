# Board
_Generated 2026-12-01 15:36 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T20:36:00Z`–`2026-12-01T20:36:02Z` (each node's own `date -u`) on the base census `2026-12-01T20:01:17Z`, **0 h 34 min 43 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `b5f4f2f3…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`b5f4f2f350d5bc0277c87780f916dc6764f824ecc24238a973d6a482354874b2`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`b5f4f2f3…`**, identical |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-01T20:36:03Z`) |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** and fence(s) `operator:sparkrun-t1-20261201` |
| lease | **1 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,802 B, sha **`7f251bba…`**, mtime **`2026-12-01 04:42:07.937411055 -0500`** local) holds fence **`operator:sparkrun-t1-20261201`** on `.31`, `.32`, `.33`, `.34` (`fenced_at` `2026-12-01T09:42:07Z`, production Aneda 2.1.2 back online 2026-12-01, serve `753d2a04b1de84b8_b3eb49145c10` / image `059889ad4f56`) and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T20:36:00Z`–`2026-12-01T20:36:02Z`) written to `2026-12-01T203600Z.json` and composed on the base census `2026-12-01T20:01:17Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`b5f4f2f3…`**, and the landed rows from `git log --since=2026-12-01T20:01:17Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T20:36:00Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **910,986,948,608 B avail** (-11,665,408, fell) · **2,916,043,870,208 B used** (+11,665,408, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **495,351 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,414,524 kB** (+58,296), `Cached` **22,173,320 kB** (+2,539,980), `AnonPages` **812,600 kB** (-10,324)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T02:38:16.804639172-05:00 container die b0e019ffaa`, newest `2026-12-01T14:53:51.208260861-05:00 container exec_die 042d2` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-01T20:36:01Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,055,083,053,056 B avail** (-16,244,793,344, fell) · **2,771,947,765,760 B used** (+16,244,793,344, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **160,351 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,202,004 kB** (+376,228), `Cached` **1,035,096 kB** (-18,488,852), `AnonPages` **221,072 kB** (-29,260)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **153** in-window `exec`, oldest `2026-12-01T14:53:00.229511076-05:00 container exec_start: CM`, newest `2026-12-01T15:22:14.559885075-05:00 container destroy d7ade2` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-01T20:36:01Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,123,048,800,256 B avail** (-13,600,022,528, fell) · **2,703,981,903,872 B used** (+13,600,022,528, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **160,411 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,203,624 kB** (+56,420), `Cached` **504,996 kB** (-11,752,392), `AnonPages` **218,600 kB** (-5,432)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **117** in-window `exec`, oldest `2026-12-01T14:50:24.398178256-05:00 container exec_start: CM`, newest `2026-12-01T15:22:14.106385728-05:00 container destroy 23780b` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-01T20:36:02Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,058,836,893,696 B avail** (-13,600,026,624, fell) · **2,768,193,810,432 B used** (+13,600,026,624, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **160,412 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,199,272 kB** (+90,220), `Cached` **503,096 kB** (-11,533,908), `AnonPages` **217,316 kB** (-5,836)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **117** in-window `exec`, oldest `2026-12-01T14:50:24.469672498-05:00 container exec_start: CM`, newest `2026-12-01T15:22:14.090731917-05:00 container destroy a1bee2` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-01T20:36:02Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **932,276,035,584 B avail** (-13,600,067,584, fell) · **2,894,754,783,232 B used** (+13,600,067,584, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **160,414 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,123,680 kB** (+116,776), `Cached` **469,220 kB** (-12,346,128), `AnonPages` **217,980 kB** (-5,332)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **117** in-window `exec`, oldest `2026-12-01T14:50:24.402319529-05:00 container exec_start: CM`, newest `2026-12-01T15:22:14.130930653-05:00 container destroy 9ed198` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T20:36:02Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,681,925,632 B avail** (-1,990,656, fell) · **2,952,348,893,184 B used** (+1,990,656, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **495,370 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,166,040 kB** (+72,764), `Cached` **61,417,352 kB** (+9,316), `AnonPages` **207,244 kB** (-14,848)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T13:20:54.965336228-05:00 container exec_create: b`, newest `2026-12-01T15:01:14.643177256-05:00 container exec_die 804e6` |

## Work Queue
```mermaid
flowchart LR
  %% 7 blocked, 7 blocker edge(s), 11 drained by session director (11)
  r1["session director · owns 11"]
  t1["embed-mistral-multimodal-embed-1b · queued"]
  t2["embed-skill-venus-0.6b · queued"]
  t3["explore-kolibri-1.1-fp8 · queued"]
  t4["inkling-2-mini-pi-lora · queued"]
  t5["ling-3.2-air-tp4 · queued"]
  t6["ling-lingsante-3.1-flash-mxfp4 · queued"]
  t7["mt-hy-mt3-30b-a3b · queued"]
  t8["picom-census-checkpoint-retention · blocked"]
  t9["picom-census-dsml-loopguard · blocked"]
  t10["picom-census-end-early · blocked"]
  t11["picom-census-engram-io-wq · blocked"]
  t12["picom-census-image-prefix · blocked"]
  t13["picom-census-interleave · blocked"]
  t14["picom-census-memory-growth · blocked"]
  t15["picom-upstream-census · queued"]
  t16["pin-cve-b-sglang · queued"]
  t17["pin-cve-c-vllm · queued"]
  t18["pin-cve-d-rebuilds · queued"]
  t15 --> t8
  t15 --> t9
  t15 --> t10
  t15 --> t11
  t15 --> t12
  t15 --> t13
  t15 --> t14
  r1 -.-> t1
  r1 -.-> t2
  r1 -.-> t3
  r1 -.-> t4
  r1 -.-> t5
  r1 -.-> t6
  r1 -.-> t7
  r1 -.-> t15
  r1 -.-> t16
  r1 -.-> t17
  r1 -.-> t18
  classDef no-recorded-edge stroke-dasharray: 4 3
```

| job | node cost | blockers | holds | status | summary |
|---|---|---|---|---|---|
| `picom-upstream-census` — Picom upstream census: re-read tags, PRs and issues and refresh the disposition table | — | — | picom-census-interleave, picom-census-checkpoint-retention, picom-census-image-prefix, picom-census-dsml-loopguard, picom-census-engram-io-wq, picom-census-memory-growth, picom-census-end-early | queued | Queued: the 2026-12-01 census check fired on new PRs #47-#50 and #43 closing, so the disposition table needs a refresh; no new tag, and no deferral reopens until its deciding experiment can run. |
| `picom-census-image-prefix` — Picom: measure engine image-prefix reuse before building the #9/#41 patch | quartet | picom-upstream-census | — | blocked | Blocked: the #9/#41 image-prefix question waits on one pin boot — two identical image+text turns then a one-pixel change, reading the engine prefix-hit figure from event=stats — before any build. |
| `picom-census-checkpoint-retention` — Picom: audit the 13 checkpoint-retention patches against our launcher before adopting any | — | picom-upstream-census | — | blocked | Blocked: a ~2 h read-only audit of the 13 checkpoint-retention patches (#21-#34) against our aneda launcher is pending; we own restarts and front.table survives, so most of the family may have no user. |
| `picom-census-end-early` — Picom: re-read DSGB10_END_EARLY at the next tag, then one boot with the knob on | quartet | picom-upstream-census | — | blocked | Blocked: DSGB10_END_EARLY (commit 147a984) must be re-read at the next tag, then one boot with the knob on plus a C16 cell and the greedy set decides it; no build now. |
| `picom-census-engram-io-wq` — Picom: trial Engram io-wq (#37) once the io_uring machine change is acceptable | quartet | picom-upstream-census | — | blocked | Blocked: the Engram io-wq probe (#37) needs a fleet-wide io_uring machine change (enable-io-uring.py, reverted after) plus one C1/C16 boot cell, and stays parked until that change is acceptable at all. |
| `picom-census-memory-growth` — Picom: measure per-rank memory growth under repeats against v2's 4 GiB cache cap | quartet | picom-upstream-census | — | blocked | Blocked: one boot — a 1M-token prompt then repeats, sampling each rank's MemAvailable every 5 s — checks whether per-rank memory plateaus inside v2's 4 GiB n-gram cache cap or climbs unbounded. |
| `picom-census-dsml-loopguard` — Picom: apply-check the DSML/LoopGuard patches, then boot the malformed-DSML fixture after #7 | quartet | picom-upstream-census | — | blocked | Blocked: a zero-boot git apply --check of the DSML/LoopGuard patches can run now, but the deciding build and boot with the malformed-DSML fixture wait on #7's replacement. |
| `picom-census-interleave` — Picom: decide whether interleaving prefill with decode helps a running decode | quartet | picom-upstream-census | — | blocked | Blocked: one build plus one boot decides whether a 131,072-token cold prefill issued during a C1 decode helps the running decode or only the waiter, over 5 runs against the pin's same cell. |
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Queued: Skill-Venus-Embedding-0.6B is a Qwen3-Embedding-0.6B fine-tune (apache-2.0), so the arm is a repo-id clone of the embed lane's qwen3 pooling recipe with readiness.inference false, scored against the base. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Queued: the pi-adapted Inkling-2-Mini LoRA (53.5 MB) serves via vLLM --enable-lora or the resident llama.cpp GGUF, then the 7-turn tool trial; the adapter names no base revision, so verify it binds the c9d02830 pin first. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Queued: Hy-MT3-30B-A3B (128 experts top-8, apache-2.0) opens a proposed mt lane as Q4_K_M GGUF on the resident llama.cpp image, then a 30-language sentence set scored against TransRubric-style reference rows. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Queued: Mistral-Multimodal-Embed-1B's custom mistral_contrastive code is in neither vLLM nor SGLang and TEI cannot load it, so the arm is a transformers 5.x dual-encoder script, first cell text-to-image retrieval on a fixed set. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | Queued: Ling-3.2-air (124B/5.5B active VL, FP8, 262k) boots TP4 on the card's day-0 dev-Ling-3.0-flash-VL image with NEXTN MTP; 30.1 GiB per node makes TP2 plausible but unproven; first cells are a d0 ladder plus one vision prompt. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | Queued: Kolibri-1.1 (75.1B/3.44B active FP8, 262k) has no arm64 image — plugin v2.0.0 needs vLLM 0.33, the resident nightly is 0.32.0rc1, the vendor GHCR is amd64-only — so build arm64 0.33 and boot TP1 at 131k first. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | Queued: LingSante-3.1-flash-MXFP4 (~560B/~25B active, 291.72 GiB) needs an SGLang image carrying the Humming MoE runner (0.1.12) and SGLANG_HUMMING_INPUT_QUANT_CONFIG; build it, boot TP4/EP4, then a medical smoke and d0 ladder. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | queued: 13 vLLM rows moved v0.32.0 -> v0.33.0 d825baf9 (closes CVE-2026-130684/5/6; 139818 unfixed <=0.34.0); one Laguna-XS boot proved 0.33.0, other 12 digest-only; glm53-flash, eugr-nightly/b12x/ornith need their own boots. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | A2 landed: 16 v0.5.22(+cu130) rows on sglang v1.0.0@02dea6 (Pillow 13.0.0; closes the criticals + CVE-2026-111391/127222; ornith-35B probe ready) and 7 dev-cu13 nightlies on 1f2a1a; 6 custom-tag rows remain. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | — Part 1 landed 2026-12-01 (2 of the nine builds). aneda 2.1.3: fork 9c474a0 (tokio 1.53.3) built on the CUDA 13.5.0 bases, manifest 815fdc15, fingerprint 9ee54829; booted by recipe file path on the quartet READY 42 s, model.slots 16 slots/4 … (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-d-rebuilds-20261201/` |

## Completed Work
Window: commits since `2026-12-01T20:01:17Z` — the base census stamp, later than the 24 h start `2026-11-30T20:36:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 15:01 | `1a8ebe04` | Refresh the status board: a 2026-12-01T200117Z census |
| 12-01 15:02 | `dddb9722` | Rebuild aneda and picom on CUDA 13.5 with tokio 1.53.3 |
| 12-01 15:07 | `1e24b83b` | Pin aneda 2.1.3 on the CUDA 13.5 rebuild |
| 12-01 15:11 | `47c5dfc1` | Pin picom on the CUDA 13.5 rebuild |
