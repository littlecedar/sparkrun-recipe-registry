# Board
_Generated 2026-12-01 18:48 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T23:48:02Z`–`2026-12-01T23:48:04Z` (each node's own `date -u`) on the base census `2026-12-01T23:36:00Z`, **0 h 12 min 2 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `02aa1333…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`02aa1333b7adb3e346db3e2dc506209d2d8c0c2ed4cbe78b9c2f5366576ef9d0`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`02aa1333…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **212 B**, mtime **`2026-12-01 16:30:58.518486068 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T23:48:02Z`–`2026-12-01T23:48:04Z`) written to `2026-12-01T234802Z.json` and composed on the base census `2026-12-01T23:36:00Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`02aa1333…`**, and the landed rows from `git log --since=2026-12-01T23:36:00Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T23:48:02Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **852,253,569,024 B avail** (-4,870,144, fell) · **2,974,777,249,792 B used** (+4,870,144, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **506,873 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,666,316 kB** (+844,100), `Cached` **19,140,056 kB** (-32,125,404), `AnonPages` **557,640 kB** (+3,708)<br>ring **484** events all-types (+0), **0** in-window lifecycle and **21** in-window `exec`, oldest `2026-12-01T17:24:32.587739400-05:00 container exec_create: b`, newest `2026-12-01T18:45:24.168051800-05:00 container exec_die 042d2` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-01T23:48:03Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **928,355,213,312 B avail** (-716,800, fell) · **2,898,675,605,504 B used** (+716,800, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **171,873 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,213,352 kB** (-2,832), `Cached` **1,596,512 kB** (+2,356), `AnonPages` **159,092 kB** (+100)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T17:57:41.323492536-05:00 container exec_die a5718`, newest `2026-12-01T18:26:57.696056944-05:00 container destroy 390e57` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-01T23:48:03Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **975,426,555,904 B avail** (-708,608, fell) · **2,851,604,148,224 B used** (+708,608, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **171,933 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,232,604 kB** (-7,256), `Cached` **17,047,148 kB** (+2,764), `AnonPages` **142,288 kB** (-1,308)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T17:26:41.632833202-05:00 container create 1d68f99`, newest `2026-12-01T18:27:00.355232180-05:00 container destroy 853f4c` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-01T23:48:04Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **907,406,999,552 B avail** (-712,704, fell) · **2,919,623,704,576 B used** (+712,704, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **171,934 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,262,204 kB** (-19,320), `Cached` **3,672,184 kB** (+4,956), `AnonPages` **156,032 kB** (-304)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T18:02:28.821467313-05:00 container exec_create: s`, newest `2026-12-01T18:27:02.530349193-05:00 container destroy ae231a` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-01T23:48:04Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **814,381,707,264 B avail** (-667,648, fell) · **3,012,649,111,552 B used** (+667,648, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **171,936 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,229,096 kB** (+1,156), `Cached` **15,933,604 kB** (+2,428), `AnonPages` **177,372 kB** (-484)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T16:20:22.989281888-05:00 container start 9d27c177`, newest `2026-12-01T18:19:37.757333483-05:00 container destroy 2575c2` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T23:48:04Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **848,433,520,640 B avail** (-3,141,632, fell) · **2,978,597,298,176 B used** (+3,141,632, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **506,892 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,174,072 kB** (+3,388), `Cached` **55,920,224 kB** (-592,184), `AnonPages` **173,616 kB** (+744)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **15** in-window `exec`, oldest `2026-12-01T17:38:25.168678660-05:00 container exec_create: b`, newest `2026-12-01T18:39:30.340783378-05:00 container exec_die 804e6` |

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
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | — Boot-prove 2026-12-01/02: the part-1 receipts stand (sensenova PASS, kimi broken on transformers 5.20.2). The part-2 window closed before the 9 media script arms and the TP=2 probe could run - renders, smoke scripts (audio8 POST /v1/audio/s… (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-c-vllm-20261201/ (probe); head:~/benchmarks/pin-cve-boot-20261201/ (per-arm boot-prove)` |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | — Boot-prove 2026-12-01/02 (part 2, partial window): 8 v1.0.0 lanes booted by recipe file path on `.31`-`.34` - 7 PASS with `sglang: 1.0.0` observed and a chat answer (9b-dflash, sage-35b, yarn-1m, ornith-122b plain/nospec/dflash2, devsecllm-… (full note: queue.json) — evidence: `~/benchmarks/pin-cve-b-sglang-20261201/ (probe); head:~/benchmarks/pin-cve-boot-20261201/ (per-arm boot-prove)` |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: Pin/CVE phase D has 2 of 9 builds landed — aneda 2.1.3 and picom rebuilt on CUDA 13.5 bases, both booted READY (42 s, 119 s) and stopped clean — leaving the llama.cpp, dsv41 chain, glm53, kolibri and decision2 rebuilds. |

## Completed Work
Window: commits since `2026-12-01T23:36:00Z` — the base census stamp, later than the 24 h start `2026-11-30T23:48:02Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 18:36 | `8e9f21ff` | Refresh the status board: a 2026-12-01T233600Z census |
