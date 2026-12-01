# Board
_Generated 2026-12-01 16:31 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T21:31:30Z`–`2026-12-01T21:31:32Z` (each node's own `date -u`) on the base census `2026-12-01T21:24:01Z`, **0 h 7 min 29 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `38d58741…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`38d5874112707cfb54d540c829115e9b2e935930e13ae1426d8f9f7bec3ee966`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`38d58741…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **212 B**, mtime **`2026-12-01 16:30:58.518486068 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T21:31:30Z`–`2026-12-01T21:31:32Z`) written to `2026-12-01T213130Z.json` and composed on the base census `2026-12-01T21:24:01Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`38d58741…`**, and the landed rows from `git log --since=2026-12-01T21:24:01Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T21:31:30Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **884,588,015,616 B avail** (+5,811,896,320, rose) · **2,942,442,803,200 B used** (-5,811,896,320, fell)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **498,681 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,304,896 kB** (+1,561,968), `Cached` **111,843,160 kB** (+24,736,752), `AnonPages` **789,108 kB** (-1,477,428)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T02:38:20.042252352-05:00 container destroy 3bae81`, newest `2026-12-01T15:51:00.334042293-05:00 container destroy fe52d5` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-01T21:31:30Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **961,779,093,504 B avail** (-10,882,494,464, fell) · **2,865,251,725,312 B used** (+10,882,494,464, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **163,681 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,117,152 kB** (+2,414,728), `Cached` **1,872,580 kB** (-14,460,988), `AnonPages` **227,240 kB** (-1,015,344)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **36** in-window `exec`, oldest `2026-12-01T15:50:55.785023103-05:00 container exec_die d72b0`, newest `2026-12-01T16:30:15.499451375-05:00 container destroy 4f7438` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-01T21:31:31Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,003,941,376,000 B avail** (-10,882,277,376, fell) · **2,823,089,328,128 B used** (+10,882,277,376, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **163,741 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,163,692 kB** (+2,337,808), `Cached` **444,608 kB** (-15,953,824), `AnonPages` **222,932 kB** (-1,026,312)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **12** in-window `exec`, oldest `2026-12-01T16:00:24.360048563-05:00 container exec_create: s`, newest `2026-12-01T16:30:15.463559297-05:00 container destroy b8d38f` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-01T21:31:31Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **940,305,805,312 B avail** (-14,633,156,608, fell) · **2,886,724,898,816 B used** (+14,633,156,608, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **163,742 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,160,628 kB** (+2,163,076), `Cached` **487,220 kB** (-13,254,760), `AnonPages` **230,316 kB** (-944,352)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **12** in-window `exec`, oldest `2026-12-01T15:21:11.344221281-05:00 image tag sha256:0bbe350`, newest `2026-12-01T16:30:15.462024714-05:00 container destroy 6b51b2` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-01T21:31:32Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **846,758,350,848 B avail** (-14,605,770,752, fell) · **2,980,272,467,968 B used** (+14,605,770,752, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **163,744 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,169,520 kB** (+2,098,072), `Cached` **472,728 kB** (-13,177,476), `AnonPages` **230,760 kB** (-932,952)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **12** in-window `exec`, oldest `2026-12-01T15:18:38.554940175-05:00 container create 8afb533`, newest `2026-12-01T16:30:15.475042299-05:00 container destroy c883ca` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T21:31:32Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,668,453,888 B avail** (-450,560, fell) · **2,952,362,364,928 B used** (+450,560, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **498,700 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,162,016 kB** (+13,220), `Cached` **76,646,096 kB** (+1,008), `AnonPages` **206,944 kB** (-1,144)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T13:25:59.413254151-05:00 container exec_create: b`, newest `2026-12-01T15:56:31.709453546-05:00 container exec_die 804e6` |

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
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §6. Fine-tune of Qwen/Qwen3-Embedding-0.6B, 595,776,512 params F32 (2,394,589,855 B repo), 1,024-dim, apache-2.0. Same qwen3 pooling architecture as recipes/embed/qwen3-embedding-0.6b-vllm-b12x.ya… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/embed-skill-venus-embedding-0.6b-vllm/` |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §3. PEFT LoRA (53,507,400 B, plus an identical vllm/ copy) on thinkingmachines/Inkling-2-Mini; apache-2.0; the card reports +12.7 points on Terminal-Bench 2.1 at a 1 h budget. Two routes: vLLM --e… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/inkling-2-mini-pi-adapted-lora/` |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §4. 30,064,725,888 params, 48 layers, 128 experts top-8, configured 262,144 context (the card recommends max_context 8192 per call), 60,144,285,893 B BF16, apache-2.0. Both engines carry the archi… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/hy-mt3-30b-a3b-mt-q4km-llamacpp/` |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §2. 1.24B-param dual encoder (ViT 409M + spatio-temporal 50M + text 783M), 1,024-dim, 2,500,481,719 B, apache-2.0. model_type mistral_contrastive with custom modeling code; vLLM and SGLang carry n… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/embed-mistral-multimodal-embed-1b-transformers/` |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §7. 124B total / 5.5B active hybrid-linear MoE VL, 262,144 context, 129,299,950,046 B FP8 (120.42 GiB), MIT. The card's day-0 image lmsysorg/sglang:dev-Ling-3.0-flash-VL publishes an arm64 manifes… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/ling-3.2-air-tp4-sglang/` |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §1. New model, not a re-pin: model_type kolibri1_1 with 4:1 sliding-window-to-sparse attention; 77,556,017,718 B FP8 weights (72.23 GiB), 75.1B total / 3.44B active, 262,144 native context, apache… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/kolibri-1.1-fp8-vllm/` |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §5. ~560B total / ~25B active (294.3B stored params, 277.8B of them I8 packing MXFP4 pairs), 72 layers, 512 experts top-8, 262,144 context, 313,231,877,012 B (291.72 GiB), MIT. SGLang main carries… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/lingsante-3.1-flash-mxfp4-tp4-sglang/` |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: sensenova ref arm receipted after a readiness fix; kimi ref arm broken on 0.33.0 (transformers 5.20.2); TP=2 + 9 media arms still owe boots. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: 6 v1.0.0 lanes receipted (engine reports sglang 1.0.0, chat answered); minimax-h3 statically broken on 1.0.0; 15 sglang lanes still owe boots. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | — Part 1 landed 2026-12-01 (2 of the nine builds). aneda 2.1.3: fork 9c474a0 (tokio 1.53.3) built on the CUDA 13.5.0 bases, manifest 815fdc15, fingerprint 9ee54829; booted by recipe file path on the quartet READY 42 s, model.slots 16 slots/4 … (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-d-rebuilds-20261201/` |

## Completed Work
Window: commits since `2026-12-01T21:24:01Z` — the base census stamp, later than the 24 h start `2026-11-30T21:31:30Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 16:24 | `cce65a7b` | Refresh the status board: a 2026-12-01T212401Z census |
