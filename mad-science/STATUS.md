# Board
_Generated 2026-12-01 22:00 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-02T03:00:00Z`–`2026-12-02T03:00:02Z` (each node's own `date -u`) on the base census `2026-12-02T02:48:01Z`, **0 h 11 min 59 s** after it: **6 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.33`, `.34`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `29eec2f8…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`29eec2f80248ea0deafc4d7cd17b8789f033ab43403c73d5706186bb7550e8c0`** read locally: **277 tasks: 255 done, 11 queued, 10 blocked, 0 running, 1 ask — 22 open**; the head clone reads **`29eec2f8…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **180 B**, mtime **`2026-12-01 18:50:43.544293696 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-02T03:00:00Z`–`2026-12-02T03:00:02Z`) written to `2026-12-02T030000Z.json` and composed on the base census `2026-12-02T02:48:01Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`29eec2f8…`**, and the landed rows from `git log --since=2026-12-02T02:48:01Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-02T03:00:00Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **789,248,118,784 B avail** (-1,003,520, fell) · **3,037,782,700,032 B used** (+1,003,520, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **518,391 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,558,088 kB** (+601,364), `Cached` **32,999,236 kB** (+6,828), `AnonPages` **655,356 kB** (+56,592)<br>ring **354** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T17:39:08.110690330-05:00 container exec_die 042d2`, newest `2026-12-01T21:46:48.579895690-05:00 container exec_die 042d2` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-02T03:00:01Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **867,511,169,024 B avail** (-622,592, fell) · **2,959,519,649,792 B used** (+622,592, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **183,391 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,178,592 kB** (-14,104), `Cached` **47,450,460 kB** (+4,852), `AnonPages` **167,936 kB** (-856)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T20:44:04.071054846-05:00 container exec_start: ba`, newest `2026-12-01T21:35:52.197828108-05:00 container destroy d7fec0` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-02T03:00:01Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **916,274,958,336 B avail** (-671,744, fell) · **2,910,755,745,792 B used** (+671,744, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **183,451 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,223,960 kB** (+7,720), `Cached` **45,849,064 kB** (+5,460), `AnonPages` **140,932 kB** (-2,096)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T20:43:36.631194674-05:00 container exec_start: sh`, newest `2026-12-01T21:36:22.631377284-05:00 container destroy 267045` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-02T03:00:01Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **828,374,405,120 B avail** (-1,400,832, fell) · **2,998,656,299,008 B used** (+1,400,832, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **183,452 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **121,888,900 kB** (-1,229,716), `Cached` **1,281,128 kB** (-29,322,484), `AnonPages` **1,412,104 kB** (+1,277,224)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **22** in-window `exec`, oldest `2026-12-01T20:34:00.861072281-05:00 container exec_create: s`, newest `2026-12-01T21:59:51.113288118-05:00 container exec_die 04de1` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-02T03:00:02Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **683,849,740,288 B avail** (+345,452,544, rose) · **3,143,181,078,528 B used** (-345,452,544, fell)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **183,454 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,330,068 kB** (+40,425,536), `Cached` **284,564 kB** (-80,377,204), `AnonPages` **169,824 kB** (-5,179,732)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **24** in-window `exec`, oldest `2026-12-01T20:36:33.021263559-05:00 container exec_die 56a81`, newest `2026-12-01T21:59:47.489512018-05:00 container exec_die 74fc0` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-02T03:00:02Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **777,600,499,712 B avail** (-232,587,264, fell) · **3,049,430,319,104 B used** (+232,587,264, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **518,410 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,574,664 kB** (+1,570,104), `Cached` **59,655,840 kB** (-1,747,264), `AnonPages` **273,840 kB** (-38,484)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **66** in-window `exec`, oldest `2026-12-01T18:17:49.577783798-05:00 container exec_start: ba`, newest `2026-12-01T22:00:01.629510712-05:00 container exec_start: ba` |

## Work Queue
```mermaid
flowchart LR
  %% 10 blocked, 10 blocker edge(s), 12 drained by owner (1), session director (11)
  r1["owner · owns 1"]
  r2["session director · owns 11"]
  t1["ask-ghcr-visibility-gated-images · ask"]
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
  r1 -.-> t1
  r2 -.-> t2
  r2 -.-> t3
  r2 -.-> t4
  r2 -.-> t6
  r2 -.-> t7
  r2 -.-> t10
  r2 -.-> t11
  r2 -.-> t19
  r2 -.-> t20
  r2 -.-> t21
  r2 -.-> t22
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
| `bailing-nextn-draft-init` — Ling-3.2-air: NEXTN draft init calls get_embed_and_head missing on the VL class | — | — | ling-3.2-air-tp4 | queued | Boot BLOCKED after weights+KV load: NEXTN draft init raises AttributeError get_embed_and_head on BailingMoeV3VLForConditionalGeneration. Needs a vendor-tree patch or NEXTN dropped. |
| `kolibri-sm121-sparse-kernels` — Kolibri-1.1: vendor sparse-attention kernels reject sm_121 (GB10) | — | — | explore-kolibri-1.1-fp8 | queued | Boot BLOCKED: aleph-alpha-inference v2.0.0 sparse kernels support SM90/SM100 only and GB10 is sm_121. Needs vendor support or another engine; the image itself is proven. |
| `lingsante-humming-graph-capture` — LingSante-3.1: Humming decode CUDA graph capture fails shape check (32 != 448) | — | — | ling-lingsante-3.1-flash-mxfp4 | queued | Boot BLOCKED at Humming decode-graph capture (32 != 448) after weights and NEXTN load. Needs a vendor fix or a deliberate smaller capture ceiling; the image is proven. |
| `ask-ghcr-visibility-gated-images` — Flip GHCR visibility for the three gated images (owner: 3 package-settings clicks) | — | — | — | ask | — Org-owned container packages cannot be flipped by API: PATCH settings returns 404 even with a classic token carrying admin:org,write:packages. Authenticated manifest resolves for all three; anonymous returns unauthorized. URLs: https://gith… (full note: queue.json) |
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.39 GB, sha256 verified) and the arm served /v1/embeddings at 1,024 dims on `.31`; rates and retrieval quality still unmeasured. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Boot-proven 2026-12-01: merged Q8_0 GGUF (27.82 GB) and the adapter staged, and `.34` answered a chat turn (content READY) from the cached `-hf`; Terminal-Bench delta unmeasured. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Boot-proven 2026-12-01: Q4_K_M GGUF (19.5 GB) staged and `.33` answered a chat turn (READY, finish stop); the 30-language sentence set is the next step. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.50 GB) and the arm served /v1/embeddings at 1,024 dims on `.32` — the tokenizer error was the stub, not the venv; retrieval and throughput unmeasured. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | bailing-nextn-draft-init | — | blocked | Built, pushed, pinned (ling3:tc0.16.0.dev20260813@sha256:7bea7a6d…); gate re-proven. Boot BLOCKED on NEXTN: weights+KV load on 4 ranks, then AttributeError get_embed_and_head, no request. Publication blocked: anon manifest unauthorized. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | kolibri-sm121-sparse-kernels | — | blocked | Built, pushed, pinned (kolibri11:0.33.0-aa2.0.0@sha256:67ed6df8…); gate re-proven. Boot BLOCKED: vendor sparse kernels refuse sm_121 (`requires an SM100 GPU … got 12.1`), no request. Publication blocked: anon manifest unauthorized. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | lingsante-humming-graph-capture | — | blocked | Built, pushed, pinned; gate re-proven (mixed MXFP4 layout loads). Boot BLOCKED at Humming decode-graph capture (32 != 448) after weights+NEXTN load, no request. Publication blocked: anon manifest unauthorized. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | — Boot-prove 2026-12-01/02: the part-1 receipts stand (sensenova PASS, kimi broken on transformers 5.20.2). The part-2 window closed before the 9 media script arms and the TP=2 probe could run - renders, smoke scripts (audio8 POST /v1/audio/s… (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-c-vllm-20261201/ (probe); head:~/benchmarks/pin-cve-boot-20261201/ (per-arm boot-prove)` |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | queued — 8 v1.0.0 lanes booted: 7 PASS on sglang 1.0.0 with a chat answer, cyankiwi AWQ INT4 fails on its documented weight-loader mismatch; 4/7 dev-cu13 lanes PASS, 2 blocked by the fastsafetensors TP=2 mod. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: Pin/CVE phase D has 2 of 9 builds landed — aneda 2.1.3 and picom rebuilt on CUDA 13.5 bases, both booted READY (42 s, 119 s) and stopped clean — leaving the llama.cpp, dsv41 chain, glm53, kolibri and decision2 rebuilds. |

## Completed Work
Window: commits since `2026-12-02T02:48:01Z` — the base census stamp, later than the 24 h start `2026-12-01T03:00:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 21:48 | `3a80e3a3` | Refresh the status board: a 2026-12-02T024800Z census |
