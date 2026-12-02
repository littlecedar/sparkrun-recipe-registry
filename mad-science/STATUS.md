# Board
_Generated 2026-12-01 20:36 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-02T01:36:01Z`–`2026-12-02T01:36:03Z` (each node's own `date -u`) on the base census `2026-12-02T01:24:01Z`, **0 h 12 min 0 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.34`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `e23f54fd…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`e23f54fdee3c1404d5a0f740cecc1757ab02124072025b2b765d6a79ec5eaac1`** read locally: **274 tasks: 255 done, 11 queued, 7 blocked, 0 running, 1 ask — 19 open**; the head clone reads **`e23f54fd…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **180 B**, mtime **`2026-12-01 18:50:43.544293696 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-02T01:36:01Z`–`2026-12-02T01:36:03Z`) written to `2026-12-02T013600Z.json` and composed on the base census `2026-12-02T01:24:01Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`e23f54fd…`**, and the landed rows from `git log --since=2026-12-02T01:24:01Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-02T01:36:01Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **789,289,705,472 B avail** (-1,437,696, fell) · **3,037,741,113,344 B used** (+1,437,696, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **513,351 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,501,632 kB** (+27,532), `Cached` **98,989,964 kB** (-223,732), `AnonPages` **575,136 kB** (-780)<br>ring **484** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T17:28:05.449364974-05:00 container exec_create: b`, newest `2026-12-01T19:07:24.502878858-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-02T01:36:01Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **869,913,706,496 B avail** (-1,896,448, fell) · **2,957,117,112,320 B used** (+1,896,448, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **178,351 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **25,064,888 kB** (-96,574,356), `Cached` **28,700,776 kB** (+9,071,224), `AnonPages` **3,172,356 kB** (+2,986,700)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **160** in-window `exec`, oldest `2026-12-01T20:26:10.529912038-05:00 container attach 903e449`, newest `2026-12-01T20:35:53.918390543-05:00 container exec_die 97a19` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-02T01:36:01Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **918,511,849,472 B avail** (-9,920,512, fell) · **2,908,518,854,656 B used** (+9,920,512, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **178,411 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **26,131,008 kB** (-91,073,692), `Cached` **28,941,772 kB** (+2,146,364), `AnonPages` **2,171,852 kB** (+2,012,088)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **124** in-window `exec`, oldest `2026-12-01T19:34:18.661432797-05:00 container exec_create: s`, newest `2026-12-01T20:35:54.372659755-05:00 container exec_die efd0e` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-02T01:36:02Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **837,456,044,032 B avail** (-1,544,192, fell) · **2,989,574,660,096 B used** (+1,544,192, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **178,413 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **25,688,036 kB** (-88,725,028), `Cached` **29,297,148 kB** (+498,764), `AnonPages` **2,639,852 kB** (+2,471,772)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **124** in-window `exec`, oldest `2026-12-01T19:34:19.026515361-05:00 container exec_create: s`, newest `2026-12-01T20:35:54.843841297-05:00 container exec_die a8aa4` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-02T01:36:02Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **741,293,441,024 B avail** (-1,585,152, fell) · **3,085,737,377,792 B used** (+1,585,152, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **178,414 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **25,309,252 kB** (-91,253,364), `Cached` **28,946,708 kB** (-1,151,888), `AnonPages` **3,034,884 kB** (+2,850,932)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **124** in-window `exec`, oldest `2026-12-01T19:34:19.414646915-05:00 container exec_create: s`, newest `2026-12-01T20:35:55.311968089-05:00 container exec_die 56a81` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-02T01:36:03Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **777,832,574,976 B avail** (-9,736,192, fell) · **3,049,198,243,840 B used** (+9,736,192, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **513,371 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,096,736 kB** (-13,664), `Cached` **66,700,656 kB** (+5,649,680), `AnonPages` **154,560 kB** (-10,140)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **9** in-window `exec`, oldest `2026-12-01T17:44:05.830946771-05:00 container exec_create: b`, newest `2026-12-01T20:35:07.411847361-05:00 container exec_die 804e6` |

## Work Queue
```mermaid
flowchart LR
  %% 7 blocked, 7 blocker edge(s), 12 drained by owner (1), session director (11)
  r1["owner · owns 1"]
  r2["session director · owns 11"]
  t1["ask-ghcr-visibility-gated-images · ask"]
  t2["embed-mistral-multimodal-embed-1b · queued"]
  t3["embed-skill-venus-0.6b · queued"]
  t4["explore-kolibri-1.1-fp8 · queued"]
  t5["inkling-2-mini-pi-lora · queued"]
  t6["ling-3.2-air-tp4 · queued"]
  t7["ling-lingsante-3.1-flash-mxfp4 · queued"]
  t8["mt-hy-mt3-30b-a3b · queued"]
  t9["picom-census-checkpoint-retention · blocked"]
  t10["picom-census-dsml-loopguard · blocked"]
  t11["picom-census-end-early · blocked"]
  t12["picom-census-engram-io-wq · blocked"]
  t13["picom-census-image-prefix · blocked"]
  t14["picom-census-interleave · blocked"]
  t15["picom-census-memory-growth · blocked"]
  t16["picom-upstream-census · queued"]
  t17["pin-cve-b-sglang · queued"]
  t18["pin-cve-c-vllm · queued"]
  t19["pin-cve-d-rebuilds · queued"]
  t16 --> t9
  t16 --> t10
  t16 --> t11
  t16 --> t12
  t16 --> t13
  t16 --> t14
  t16 --> t15
  r1 -.-> t1
  r2 -.-> t2
  r2 -.-> t3
  r2 -.-> t4
  r2 -.-> t5
  r2 -.-> t6
  r2 -.-> t7
  r2 -.-> t8
  r2 -.-> t16
  r2 -.-> t17
  r2 -.-> t18
  r2 -.-> t19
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
| `ask-ghcr-visibility-gated-images` — Flip GHCR visibility for the three gated images (owner: 3 package-settings clicks) | — | — | — | ask | Owner action: make three org-owned container packages public (kolibri11, sglang-ling3, sglang-lingsante). Until then every pull from outside the org returns unauthorized. |
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.39 GB, sha256 verified) and the arm served /v1/embeddings at 1,024 dims on `.31`; rates and retrieval quality still unmeasured. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Boot-proven 2026-12-01: merged Q8_0 GGUF (27.82 GB) and the adapter staged, and `.34` answered a chat turn (content READY) from the cached `-hf`; Terminal-Bench delta unmeasured. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Boot-proven 2026-12-01: Q4_K_M GGUF (19.5 GB) staged and `.33` answered a chat turn (READY, finish stop); the 30-language sentence set is the next step. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.50 GB) and the arm served /v1/embeddings at 1,024 dims on `.32` — the tokenizer error was the stub, not the venv; retrieval and throughput unmeasured. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | Boot failed 2026-12-01 on a missing aarch64 torchcodec in the pinned Ling-3.0 image (the checkpoint's own processor imports it); the 120.4 GiB FP8 body is staged complete, so the next step is an image build, then the TP4 boot. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | Queued: Kolibri-1.1 FP8 (75.1B/3.44B, 262k) is build-gated (vLLM 0.33 registers Kolibri1ForCausalLM only) and the pool body is a 10.7 MB metadata stub, not the 77.6 GB weights; image build, prefill, then boot. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | Queued: LingSante-3.1-flash-MXFP4 (560B/25B, 262k) is build-gated (no image carries bailing_hybrid + MXFP4 + Humming + ling3) and the pool body is a 19.5 MB stub, not 291.7 GiB; image build, prefill, then boot. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | queued — part 1: sensenova PASS, kimi ref broken on transformers 5.20.2; window shut before the 9 media arms and TP=2 probe (renders, smoke scripts, images staged); idol UNPROVEN (DINOv3 gate needs personal data, encoder pools refs-only). |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | queued — 8 v1.0.0 lanes booted: 7 PASS on sglang 1.0.0 with a chat answer, cyankiwi AWQ INT4 fails on its documented weight-loader mismatch; 4/7 dev-cu13 lanes PASS, 2 blocked by the fastsafetensors TP=2 mod. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: Pin/CVE phase D has 2 of 9 builds landed — aneda 2.1.3 and picom rebuilt on CUDA 13.5 bases, both booted READY (42 s, 119 s) and stopped clean — leaving the llama.cpp, dsv41 chain, glm53, kolibri and decision2 rebuilds. |

## Completed Work
Window: commits since `2026-12-02T01:24:01Z` — the base census stamp, later than the 24 h start `2026-12-01T01:36:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 20:24 | `53f7b2ba` | Refresh the status board: a 2026-12-02T012401Z census |
