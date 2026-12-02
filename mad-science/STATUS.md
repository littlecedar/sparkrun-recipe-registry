# Board
_Generated 2026-12-01 22:36 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-02T03:36:01Z`–`2026-12-02T03:36:03Z` (each node's own `date -u`) on the base census `2026-12-02T03:29:03Z`, **0 h 6 min 58 s** after it: **6 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `d4c6f02c…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`d4c6f02c1fe1993478b88b2afef8e824644e41bfd0ead25bb170e5979564202e`** read locally: **277 tasks: 256 done, 11 queued, 10 blocked, 0 running — 21 open**; the head clone reads **`d4c6f02c…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **180 B**, mtime **`2026-12-01 18:50:43.544293696 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-02T03:36:01Z`–`2026-12-02T03:36:03Z`) written to `2026-12-02T033601Z.json` and composed on the base census `2026-12-02T03:29:03Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`d4c6f02c…`**, and the landed rows from `git log --since=2026-12-02T03:29:03Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-02T03:36:01Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **789,236,400,128 B avail** (-946,176, fell) · **3,037,794,418,688 B used** (+946,176, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **520,552 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,448,200 kB** (-165,964), `Cached` **45,003,332 kB** (+4,125,756), `AnonPages` **773,728 kB** (+161,328)<br>ring **354** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T17:39:08.110690330-05:00 container exec_die 042d2`, newest `2026-12-01T21:46:48.579895690-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-02T03:36:02Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **867,306,471,424 B avail** (-202,940,416, fell) · **2,959,724,347,392 B used** (+202,940,416, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **185,552 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **49,538,476 kB** (-73,614,224), `Cached` **40,788,616 kB** (-32,335,880), `AnonPages` **3,687,720 kB** (+3,510,176)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **93** in-window `exec`, oldest `2026-12-01T21:18:10.478793573-05:00 container destroy 1f4ecd`, newest `2026-12-01T22:35:56.444082293-05:00 container exec_die 2c279` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-02T03:36:02Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **916,069,806,080 B avail** (-203,415,552, fell) · **2,910,960,898,048 B used** (+203,415,552, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **185,612 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **65,629,016 kB** (-57,560,232), `Cached` **57,618,788 kB** (-8,910,496), `AnonPages` **4,106,748 kB** (+3,953,660)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **96** in-window `exec`, oldest `2026-12-01T21:20:34.222677981-05:00 container exec_die a281b`, newest `2026-12-01T22:35:56.277544761-05:00 container exec_die 09490` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-02T03:36:03Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **828,300,427,264 B avail** (-413,696, fell) · **2,998,730,276,864 B used** (+413,696, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **185,613 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,127,676 kB** (-10,712), `Cached` **9,982,396 kB** (+8,331,080), `AnonPages` **146,572 kB** (-2,812)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T20:41:45.598434835-05:00 container exec_start: sh`, newest `2026-12-01T22:31:50.880220092-05:00 image pull lmsysorg/sgla` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-02T03:36:03Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **683,776,835,584 B avail** (-409,600, fell) · **3,143,253,983,232 B used** (+409,600, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **185,615 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,123,340 kB** (-11,260), `Cached` **9,080,436 kB** (+5,883,376), `AnonPages` **157,612 kB** (+424)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T20:38:14.200200154-05:00 container exec_start: sh`, newest `2026-12-01T22:31:51.324120952-05:00 image pull lmsysorg/sgla` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-02T03:36:03Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **777,827,385,344 B avail** (-5,996,544, fell) · **3,049,203,433,472 B used** (+5,996,544, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **520,571 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **120,430,064 kB** (-1,129,416), `Cached` **43,750,216 kB** (+8,936,272), `AnonPages` **289,860 kB** (+124,392)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **35** in-window `exec`, oldest `2026-12-01T21:47:21.098452185-05:00 container exec_start: ca`, newest `2026-12-01T22:34:31.147547440-05:00 container exec_start: ba` |

## Work Queue
```mermaid
flowchart LR
  %% 10 blocked, 10 blocker edge(s), 11 drained by session director (11)
  r1["session director · owns 11"]
  t1["bailing-nextn-draft-init · queued"]
  t2["embed-mistral-multimodal-embed-1b · queued"]
  t3["embed-skill-venus-0.6b · queued"]
  t4["explore-kolibri-1.1-fp8 · blocked"]
  t5["inkling-2-mini-pi-lora · queued"]
  t6["kolibri-sm121-sparse-kernels · queued"]
  t7["ling-3.2-air-tp4 · blocked"]
  t8["ling-lingsante-3.1-flash-mxfp4 · blocked"]
  t9["lingsante-humming-graph-capture · queued"]
  t10["mt-hy-mt3-30b-a3b · queued"]
  t11["picom-census-checkpoint-retention · blocked"]
  t12["picom-census-dsml-loopguard · blocked"]
  t13["picom-census-end-early · blocked"]
  t14["picom-census-engram-io-wq · blocked"]
  t15["picom-census-image-prefix · blocked"]
  t16["picom-census-interleave · blocked"]
  t17["picom-census-memory-growth · blocked"]
  t18["picom-upstream-census · queued"]
  t19["pin-cve-b-sglang · queued"]
  t20["pin-cve-c-vllm · queued"]
  t21["pin-cve-d-rebuilds · queued"]
  t1 --> t7
  t6 --> t4
  t9 --> t8
  t18 --> t11
  t18 --> t12
  t18 --> t13
  t18 --> t14
  t18 --> t15
  t18 --> t16
  t18 --> t17
  r1 -.-> t1
  r1 -.-> t2
  r1 -.-> t3
  r1 -.-> t5
  r1 -.-> t6
  r1 -.-> t9
  r1 -.-> t10
  r1 -.-> t18
  r1 -.-> t19
  r1 -.-> t20
  r1 -.-> t21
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
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.39 GB, sha256 verified) and the arm served /v1/embeddings at 1,024 dims on `.31`; rates and retrieval quality still unmeasured. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Boot-proven 2026-12-01: merged Q8_0 GGUF (27.82 GB) and the adapter staged, and `.34` answered a chat turn (content READY) from the cached `-hf`; Terminal-Bench delta unmeasured. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Boot-proven 2026-12-01: Q4_K_M GGUF (19.5 GB) staged and `.33` answered a chat turn (READY, finish stop); the 30-language sentence set is the next step. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.50 GB) and the arm served /v1/embeddings at 1,024 dims on `.32` — the tokenizer error was the stub, not the venv; retrieval and throughput unmeasured. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | bailing-nextn-draft-init | — | blocked | Built, pushed, pinned (ling3:tc0.16.0.dev20260813@sha256:7bea7a6d…); gate re-proven. Anonymous pull passes now the package is public. Boot BLOCKED on NEXTN: weights+KV load on 4 ranks, then AttributeError get_embed_and_head, no request. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | kolibri-sm121-sparse-kernels | — | blocked | Built, pushed, pinned (kolibri11:0.33.0-aa2.0.0@sha256:67ed6df8…); gate re-proven. Anonymous pull passes now the package is public. Boot BLOCKED: vendor sparse kernels refuse sm_121 (`requires an SM100 GPU … got 12.1`), no request. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | lingsante-humming-graph-capture | — | blocked | Built, pushed, pinned; gate re-proven (mixed MXFP4 layout loads). Anonymous pull passes now the package is public. Boot BLOCKED at Humming decode-graph capture (32 != 448) after weights+NEXTN load, no request. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | queued: v0.33.0 boot-prove COMPLETE — 8 media arms PASS, idol UNPROVEN on the DINOv3 gate, Laguna-M.1 TP=2 PASS (10/10 staged arms); eugr-nightly and b12x families untouched. Qwen pair needed a flashinfer-cache launcher repair. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | queued — 8 v1.0.0 lanes booted: 7 PASS on sglang 1.0.0 with a chat answer, cyankiwi AWQ INT4 fails on its documented weight-loader mismatch; 4/7 dev-cu13 lanes PASS, 2 blocked by the fastsafetensors TP=2 mod. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: Pin/CVE phase D has 2 of 9 builds landed — aneda 2.1.3 and picom rebuilt on CUDA 13.5 bases, both booted READY (42 s, 119 s) and stopped clean — leaving the llama.cpp, dsv41 chain, glm53, kolibri and decision2 rebuilds. |

## Completed Work
Window: commits since `2026-12-02T03:29:03Z` — the base census stamp, later than the 24 h start `2026-12-01T03:36:01Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 22:29 | `31b56ffc` | Refresh the status board: a 2026-12-02T032902Z census |
| 12-01 22:29 | `f8c6bf96` | say what actually blocks the three built arms now the packages pull |
