# Board
_Generated 2026-12-01 18:00 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T23:00:00Z`–`2026-12-01T23:00:03Z` (each node's own `date -u`) on the base census `2026-12-01T22:48:02Z`, **0 h 11 min 58 s** after it: **7 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.35`; `/v1/models` **200**, `/health` **200** on `.32` |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `587be7db…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`587be7dbfc35295804086302c115dc8699c0379270f8150a25d7667acc29869d`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`587be7db…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **212 B**, mtime **`2026-12-01 16:30:58.518486068 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T23:00:00Z`–`2026-12-01T23:00:03Z`) written to `2026-12-01T230000Z.json` and composed on the base census `2026-12-01T22:48:02Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`587be7db…`**, and the landed rows from `git log --since=2026-12-01T22:48:02Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T23:00:00Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **852,364,828,672 B avail** (-13,733,888, fell) · **2,974,665,990,144 B used** (+13,733,888, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **503,991 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **120,083,672 kB** (+60,297,556), `Cached` **38,376,004 kB** (-27,504), `AnonPages` **749,264 kB** (-542,476)<br>ring **524** events all-types (+0), **0** in-window lifecycle and **46** in-window `exec`, oldest `2026-12-01T17:15:39.131349476-05:00 container exec_create: b`, newest `2026-12-01T17:59:22.333938778-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-01T23:00:01Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **928,974,614,528 B avail** (-839,680, fell) · **2,898,056,204,288 B used** (+839,680, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **168,991 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **46,900,200 kB** (-74,868,580), `Cached` **45,281,456 kB** (+43,466,580), `AnonPages` **1,005,024 kB** (-228,888)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **69** in-window `exec`, oldest `2026-12-01T17:33:31.864866940-05:00 container exec_die 7cf48`, newest `2026-12-01T17:59:47.000878030-05:00 container exec_die a5718` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-01T23:00:01Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **1**, `/v1/models` **200**, `/health` **200**<br>root **975,428,579,328 B avail** (+100,986,880, rose) · **2,851,602,124,800 B used** (-100,986,880, fell)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **169,051 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **19,506,268 kB** (-5,056,644), `Cached` **18,354,280 kB** (-3,103,040), `AnonPages` **4,987,804 kB** (+2,656,240)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **27** in-window `exec`, oldest `2026-12-01T17:26:36.656597980-05:00 container create c0554c7`, newest `2026-12-01T17:52:00.517750545-05:00 container exec_die 853f4` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-01T23:00:02Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **908,030,488,576 B avail** (-1,564,672, fell) · **2,919,000,215,552 B used** (+1,564,672, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **169,053 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **41,942,364 kB** (-81,326,716), `Cached` **24,752,804 kB** (-34,076,856), `AnonPages` **7,957,788 kB** (+7,779,536)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **69** in-window `exec`, oldest `2026-12-01T16:10:06.379809264-05:00 container exec_die 596cb`, newest `2026-12-01T17:59:52.935004239-05:00 container exec_die 3e777` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-01T23:00:03Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **814,677,258,240 B avail** (-675,840, fell) · **3,012,353,560,576 B used** (+675,840, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **169,055 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,251,148 kB** (+1,976), `Cached` **62,284,652 kB** (+1,136), `AnonPages` **189,608 kB** (+3,908)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T15:21:37.378114006-05:00 container exec_create: k`, newest `2026-12-01T17:16:05.312360619-05:00 image pull vllm/vllm-ope` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T23:00:03Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **848,379,289,600 B avail** (-52,469,760, fell) · **2,978,651,529,216 B used** (+52,469,760, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **504,011 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **61,557,004 kB** (-61,600,528), `Cached` **53,778,948 kB** (-8,248,596), `AnonPages` **560,520 kB** (+383,368)<br>ring **264** events all-types (+0), **0** in-window lifecycle and **56** in-window `exec`, oldest `2026-12-01T16:57:56.042240465-05:00 container exec_start: ba`, newest `2026-12-01T17:59:44.399006727-05:00 container exec_start: ba` |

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
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.39 GB, sha256 verified) and the arm served /v1/embeddings at 1,024 dims on `.31`; rates and retrieval quality still unmeasured. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Boot-proven 2026-12-01: merged Q8_0 GGUF (27.82 GB) and the adapter staged, and `.34` answered a chat turn (content READY) from the cached `-hf`; Terminal-Bench delta unmeasured. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Boot-proven 2026-12-01: Q4_K_M GGUF (19.5 GB) staged and `.33` answered a chat turn (READY, finish stop); the 30-language sentence set is the next step. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.50 GB) and the arm served /v1/embeddings at 1,024 dims on `.32` — the tokenizer error was the stub, not the venv; retrieval and throughput unmeasured. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | Boot failed 2026-12-01 on a missing aarch64 torchcodec in the pinned Ling-3.0 image (the checkpoint's own processor imports it); the 120.4 GiB FP8 body is staged complete, so the next step is an image build, then the TP4 boot. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | Queued: Kolibri-1.1 FP8 (75.1B/3.44B, 262k) is build-gated (vLLM 0.33 registers Kolibri1ForCausalLM only) and the pool body is a 10.7 MB metadata stub, not the 77.6 GB weights; image build, prefill, then boot. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | Queued: LingSante-3.1-flash-MXFP4 (560B/25B, 262k) is build-gated (no image carries bailing_hybrid + MXFP4 + Humming + ling3) and the pool body is a 19.5 MB stub, not 291.7 GiB; image build, prefill, then boot. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: sensenova ref arm receipted after a readiness fix; kimi ref arm broken on 0.33.0 (transformers 5.20.2); TP=2 + 9 media arms still owe boots. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: 6 v1.0.0 lanes receipted (engine reports sglang 1.0.0, chat answered); minimax-h3 statically broken on 1.0.0; 15 sglang lanes still owe boots. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: Pin/CVE phase D has 2 of 9 builds landed — aneda 2.1.3 and picom rebuilt on CUDA 13.5 bases, both booted READY (42 s, 119 s) and stopped clean — leaving the llama.cpp, dsv41 chain, glm53, kolibri and decision2 rebuilds. |

## Completed Work
Window: commits since `2026-12-01T22:48:02Z` — the base census stamp, later than the 24 h start `2026-11-30T23:00:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 17:48 | `c726f612` | Refresh the status board: a 2026-12-01T224802Z census |
