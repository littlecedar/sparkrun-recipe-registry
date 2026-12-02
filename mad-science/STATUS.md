# Board
_Generated 2026-12-01 21:24 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-02T02:24:02Z`–`2026-12-02T02:24:04Z` (each node's own `date -u`) on the base census `2026-12-02T02:12:02Z`, **0 h 12 min 0 s** after it: **6 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `db224675…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`db224675ea3dd11827d5c4acc224f7fd1cebc698a3c0226af8ddf7fd9c3b7294`** read locally: **277 tasks: 255 done, 11 queued, 10 blocked, 0 running, 1 ask — 22 open**; the head clone reads **`db224675…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **180 B**, mtime **`2026-12-01 18:50:43.544293696 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-02T02:24:02Z`–`2026-12-02T02:24:04Z`) written to `2026-12-02T022401Z.json` and composed on the base census `2026-12-02T02:12:02Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`db224675…`**, and the landed rows from `git log --since=2026-12-02T02:12:02Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-02T02:24:02Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **789,262,667,776 B avail** (-15,220,736, fell) · **3,037,768,151,040 B used** (+15,220,736, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **516,232 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,370,880 kB** (-138,664), `Cached` **63,447,528 kB** (+3,494,508), `AnonPages` **738,360 kB** (+167,176)<br>ring **484** events all-types (+0), **0** in-window lifecycle and **12** in-window `exec`, oldest `2026-12-01T17:29:58.825048970-05:00 container exec_create: b`, newest `2026-12-01T21:21:04.053248363-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-02T02:24:02Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **868,236,271,616 B avail** (-1,388,617,728, fell) · **2,958,794,547,200 B used** (+1,388,617,728, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **181,232 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **95,343,860 kB** (-27,785,168), `Cached` **28,628,492 kB** (+20,962,776), `AnonPages` **5,522,312 kB** (+5,368,612)<br>ring **254** events all-types (-2), **0** in-window lifecycle and **105** in-window `exec`, oldest `2026-12-01T20:39:28.692997937-05:00 container exec_create: s`, newest `2026-12-01T21:23:31.507343774-05:00 container exec_die 9f26c` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-02T02:24:02Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **917,008,412,672 B avail** (-1,214,758,912, fell) · **2,910,022,291,456 B used** (+1,214,758,912, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **181,292 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **94,929,896 kB** (-28,291,400), `Cached` **27,590,648 kB** (+18,206,712), `AnonPages` **5,681,468 kB** (+5,544,816)<br>ring **253** events all-types (-3), **0** in-window lifecycle and **102** in-window `exec`, oldest `2026-12-01T20:36:44.648401827-05:00 container exec_start: sh`, newest `2026-12-01T21:23:31.578351671-05:00 container exec_die a281b` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-02T02:24:03Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **837,158,293,504 B avail** (-688,128, fell) · **2,989,872,410,624 B used** (+688,128, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **181,294 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,224,268 kB** (-1,312), `Cached` **16,783,764 kB** (+5,838,740), `AnonPages` **127,204 kB** (-5,996)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T20:28:37.806959183-05:00 container exec_start: ca`, newest `2026-12-01T20:45:20.406070955-05:00 container destroy a8aa48` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-02T02:24:03Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **740,995,760,128 B avail** (-9,060,352, fell) · **3,086,035,058,688 B used** (+9,060,352, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **181,295 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,218,172 kB** (+22,336), `Cached` **13,082,412 kB** (+1,653,660), `AnonPages` **138,372 kB** (-3,364)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T20:28:37.828183376-05:00 container exec_start: ca`, newest `2026-12-01T20:45:20.446162337-05:00 container destroy 56a814` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-02T02:24:04Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **777,844,039,680 B avail** (-9,076,736, fell) · **3,049,186,779,136 B used** (+9,076,736, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **516,251 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,166,484 kB** (+584), `Cached` **68,384,604 kB** (+1,602,636), `AnonPages` **172,200 kB** (+4,880)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T17:45:22.659810572-05:00 container exec_create: b`, newest `2026-12-01T20:46:23.066519868-05:00 container exec_die 804e6` |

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
Window: commits since `2026-12-02T02:12:02Z` — the base census stamp, later than the 24 h start `2026-12-01T02:24:01Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 21:12 | `13034461` | Refresh the status board: a 2026-12-02T021202Z census |
| 12-01 21:16 | `fdd54002` | Accept the upstream device fix in the fastsafetensors TP=2 post-patch gate |
| 12-01 21:16 | `d0e17c5e` | State the suite total the new fastsafetensors gate tests discover |
| 12-01 21:17 | `5746f29d` | Correct the stated suite total to one line per count |
| 12-01 21:21 | `54435c4a` | Point the GHCR visibility ask at ViBoard thread t94 with full URLs |
