# Board
_Generated 2026-12-01 16:24 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T21:24:01Z`–`2026-12-01T21:24:03Z` (each node's own `date -u`) on the base census `2026-12-01T20:36:00Z`, **0 h 48 min 1 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; the fenced hosts hold running containers on `.31`, `.32`, `.33`, `.34`, excluded from research accounting; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `21f3f1ee…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`21f3f1eec181123b5126de701ba11e1a5a988dd6c0d0c0132f400d60dccdfd4b`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`21f3f1ee…`**, identical |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-01T21:24:04Z`) |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** and fence(s) `operator:sparkrun-t1-20261201` |
| lease | **1 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,802 B, sha **`7f251bba…`**, mtime **`2026-12-01 04:42:07.937411055 -0500`** local) holds fence **`operator:sparkrun-t1-20261201`** on `.31`, `.32`, `.33`, `.34` (`fenced_at` `2026-12-01T09:42:07Z`, production Aneda 2.1.2 back online 2026-12-01, serve `753d2a04b1de84b8_b3eb49145c10` / image `059889ad4f56`) and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T21:24:01Z`–`2026-12-01T21:24:03Z`) written to `2026-12-01T212401Z.json` and composed on the base census `2026-12-01T20:36:00Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`21f3f1ee…`**, and the landed rows from `git log --since=2026-12-01T20:36:00Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T21:24:01Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **878,776,119,296 B avail** (-32,210,829,312, fell) · **2,948,254,699,520 B used** (+32,210,829,312, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **498,232 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **120,742,928 kB** (-1,671,596), `Cached` **87,106,408 kB** (+64,933,088), `AnonPages` **2,266,536 kB** (+1,453,936)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T02:38:20.042252352-05:00 container destroy 3bae81`, newest `2026-12-01T15:51:00.334042293-05:00 container destroy fe52d5` |
| .31 | **fenced serve** — excluded from the research census | `2026-12-01T21:24:01Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **972,661,587,968 B avail** (-82,421,465,088, fell) · **2,854,369,230,848 B used** (+82,421,465,088, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **163,232 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **120,702,424 kB** (-2,499,580), `Cached` **16,333,568 kB** (+15,298,472), `AnonPages` **1,242,584 kB** (+1,021,512)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **174** in-window `exec`, oldest `2026-12-01T15:22:13.230565496-05:00 container exec_die d7ade`, newest `2026-12-01T16:22:37.591758153-05:00 container start c1beb484` |
| .32 | **fenced serve** — excluded from the research census | `2026-12-01T21:24:02Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,014,823,653,376 B avail** (-108,225,146,880, fell) · **2,812,207,050,752 B used** (+108,225,146,880, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **163,292 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **120,825,884 kB** (-2,377,740), `Cached` **16,398,432 kB** (+15,893,436), `AnonPages` **1,249,244 kB** (+1,030,644)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **206** in-window `exec`, oldest `2026-12-01T15:57:36.352091904-05:00 container exec_start: ba`, newest `2026-12-01T16:22:41.054057255-05:00 container start 8b28edfa` |
| .33 | **fenced serve** — excluded from the research census | `2026-12-01T21:24:02Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **954,938,961,920 B avail** (-103,897,931,776, fell) · **2,872,091,742,208 B used** (+103,897,931,776, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **163,293 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **120,997,552 kB** (-2,201,720), `Cached` **13,741,980 kB** (+13,238,884), `AnonPages` **1,174,668 kB** (+957,352)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **141** in-window `exec`, oldest `2026-12-01T15:18:55.783076778-05:00 container exec_start: ba`, newest `2026-12-01T16:22:44.112431210-05:00 container start f1db0a19` |
| .34 | **fenced serve** — excluded from the research census | `2026-12-01T21:24:03Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **861,364,121,600 B avail** (-70,911,913,984, fell) · **2,965,666,697,216 B used** (+70,911,913,984, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **163,295 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **121,071,448 kB** (-2,052,232), `Cached` **13,650,204 kB** (+13,180,984), `AnonPages` **1,163,712 kB** (+945,732)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **81** in-window `exec`, oldest `2026-12-01T15:17:34.811745233-05:00 container exec_die 99516`, newest `2026-12-01T16:22:47.146828453-05:00 container start f5573d73` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T21:24:03Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,668,904,448 B avail** (-13,021,184, fell) · **2,952,361,914,368 B used** (+13,021,184, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **498,251 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,148,796 kB** (-17,244), `Cached` **76,645,088 kB** (+15,227,736), `AnonPages` **208,088 kB** (+844)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **9** in-window `exec`, oldest `2026-12-01T13:25:59.413254151-05:00 container exec_create: b`, newest `2026-12-01T15:56:31.709453546-05:00 container exec_die 804e6` |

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
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: sensenova ref arm receipted after a readiness fix; kimi ref arm broken on 0.33.0 (transformers 5.20.2); TP=2 + 9 media arms still owe boots. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: 6 v1.0.0 lanes receipted (engine reports sglang 1.0.0, chat answered); minimax-h3 statically broken on 1.0.0; 15 sglang lanes still owe boots. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | — Part 1 landed 2026-12-01 (2 of the nine builds). aneda 2.1.3: fork 9c474a0 (tokio 1.53.3) built on the CUDA 13.5.0 bases, manifest 815fdc15, fingerprint 9ee54829; booted by recipe file path on the quartet READY 42 s, model.slots 16 slots/4 … (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-d-rebuilds-20261201/` |

## Completed Work
Window: commits since `2026-12-01T20:36:00Z` — the base census stamp, later than the 24 h start `2026-11-30T21:24:01Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 15:36 | `6ed33f4d` | Refresh the status board: a 2026-12-01T203600Z census |
| 12-01 15:36 | `a27305fc` | Record the aneda and picom rebuilds in the audit and the queue |
| 12-01 16:15 | `15a30c82` | Boot-prove the phase B/C pin moves and record nine per-arm receipts |
