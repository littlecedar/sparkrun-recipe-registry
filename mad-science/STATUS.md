# Board
_Generated 2026-12-01 17:00 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T22:00:58Z`–`2026-12-01T22:01:00Z` (each node's own `date -u`) on the base census `2026-12-01T22:00:00Z`, **0 h 0 min 58 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.34`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `79d75f39…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`79d75f3904086c8739df4d886de34db8a6d33a1427b1b6b990f7dd7afb7778fd`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`38d58741…`**, **differs** |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **212 B**, mtime **`2026-12-01 16:30:58.518486068 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T22:00:58Z`–`2026-12-01T22:01:00Z`) written to `2026-12-01T220057Z.json` and composed on the base census `2026-12-01T22:00:00Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`79d75f39…`**, and the landed rows from `git log --since=2026-12-01T22:00:00Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T22:00:58Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **852,418,818,048 B avail** (-147,456, fell) · **2,974,612,000,768 B used** (+147,456, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **500,449 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,147,692 kB** (-3,728), `Cached` **106,307,932 kB** (+288,884), `AnonPages` **851,088 kB** (+2,740)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T02:38:20.042252352-05:00 container destroy 3bae81`, newest `2026-12-01T15:51:00.334042293-05:00 container destroy fe52d5` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-01T22:00:58Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **929,615,769,600 B avail** (-684,032, fell) · **2,897,415,049,216 B used** (+684,032, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **165,448 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **122,805,660 kB** (-279,376), `Cached` **5,503,420 kB** (-27,999,284), `AnonPages` **209,048 kB** (+36,360)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **24** in-window `exec`, oldest `2026-12-01T15:56:36.122164097-05:00 container exec_create: b`, newest `2026-12-01T17:00:56.581962576-05:00 container exec_die c9122` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-01T22:00:59Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **976,057,888,768 B avail** (-626,688, fell) · **2,850,972,815,360 B used** (+626,688, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **165,509 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,293,004 kB** (+168,260), `Cached` **426,328 kB** (-29,605,244), `AnonPages` **192,184 kB** (+29,044)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **6** in-window `exec`, oldest `2026-12-01T16:04:51.648568306-05:00 container exec_start: sh`, newest `2026-12-01T17:00:39.820725618-05:00 container exec_die 63c0f` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-01T22:00:59Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **908,034,363,392 B avail** (-593,920, fell) · **2,918,996,340,736 B used** (+593,920, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **165,510 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,298,360 kB** (+189,756), `Cached` **468,076 kB** (-28,365,768), `AnonPages` **192,916 kB** (+19,432)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **6** in-window `exec`, oldest `2026-12-01T16:04:08.372496644-05:00 container exec_start: ba`, newest `2026-12-01T17:00:40.208978062-05:00 container exec_die 524f6` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-01T22:01:00Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **814,680,252,416 B avail** (-565,248, fell) · **3,012,350,566,400 B used** (+565,248, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **165,512 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,276,008 kB** (+156,144), `Cached` **4,105,960 kB** (-25,730,636), `AnonPages` **204,380 kB** (+15,836)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **6** in-window `exec`, oldest `2026-12-01T15:21:23.502661754-05:00 container start 9ed19818`, newest `2026-12-01T17:00:40.592060964-05:00 container exec_die 8edf3` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T22:01:00Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **848,506,064,896 B avail** (+20,480, rose) · **2,978,524,753,920 B used** (-20,480, fell)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **500,468 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,032,704 kB** (-68,812), `Cached` **66,207,832 kB** (+3,782,184), `AnonPages` **191,648 kB** (-29,168)<br>ring **264** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T13:36:55.351358550-05:00 container exec_die 804e6`, newest `2026-12-01T16:59:44.380479972-05:00 container exec_die 804e6` |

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
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Queued: Skill-Venus-Embedding-0.6B is a Qwen3-0.6B repo-id swap, but its pool snapshot is a 1,410 B config-only stub — vLLM found no weights, watchdog stopped at t=24 s; prefill the body, then reboot. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Queued: Inkling-2-Mini's pi LoRA arm cannot boot — the adapted GGUF is absent from the pool and the pinned llama.cpp build has no HTTPS client; stage it, and verify the adapter binds the pinned base c9d02830. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Queued: Hy-MT3-30B-A3B's Q4_K_M GGUF (19.5 GB) is absent from the pool and the pinned llama.cpp build has no HTTPS client, so the translation arm could not boot; stage the GGUF, then reboot. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Queued: Mistral-Multimodal-Embed-1B needs a transformers 5.x dual-encoder script arm; the boot failed on a venv missing sentencepiece/tiktoken and a 1,100 B config-only stub (2.48 GB weights unstaged) — stage the body and fix the venv. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | Queued: Ling-3.2-air TP4 on the day-0 dev-Ling-3.0-flash-VL image (relayed to all four ranks) failed at a 12.2 MB metadata-only snapshot, SGLang finding no processing class; prefill the 120.42 GiB body, then reboot. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | Queued: Kolibri-1.1 FP8 (75.1B/3.44B active, 262k) has weights on the pool but no bootable engine — vLLM 0.33 registers Kolibri1ForCausalLM only, not kolibri1_1, so the aleph-alpha v2 plugin must be baked or staged first. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | Queued: LingSante-3.1-flash-MXFP4 (291.72 GiB, TP4 ~73 GiB/node) needs an SGLang build carrying bailing_hybrid, Humming 0.1.12 and ling3 parsers; no published image has them, and dev-Ling-3.0-flash-VL is the base, not bootable as-is. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: sensenova ref arm receipted after a readiness fix; kimi ref arm broken on 0.33.0 (transformers 5.20.2); TP=2 + 9 media arms still owe boots. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: 6 v1.0.0 lanes receipted (engine reports sglang 1.0.0, chat answered); minimax-h3 statically broken on 1.0.0; 15 sglang lanes still owe boots. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: Pin/CVE phase D has 2 of 9 builds landed — aneda 2.1.3 and picom rebuilt on CUDA 13.5 bases, both booted READY (42 s, 119 s) and stopped clean — leaving the llama.cpp, dsv41 chain, glm53, kolibri and decision2 rebuilds. |

## Completed Work
Window: commits since `2026-12-01T22:00:00Z` — the base census stamp, later than the 24 h start `2026-11-30T22:00:57Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 17:00 | `609b56a5` | Refresh the status board: a 2026-12-01T220000Z census |
