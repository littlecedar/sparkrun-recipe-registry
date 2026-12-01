# Board
_Generated 2026-12-01 13:12 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T18:12:02Z`–`2026-12-01T18:12:03Z` (each node's own `date -u`) on the base census `2026-12-01T09:48:02Z`, **8 h 24 min 0 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; the fenced hosts hold running containers on `.31`, `.32`, `.33`, `.34`, excluded from research accounting; `/v1/models` **200**, `/health` **200** on `.31` |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `a88a3d48…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`a88a3d48377c7d46a48e9083e92ad18f606428a203b0a8dde430394ef57422a7`** read locally: **273 tasks: 254 done, 12 queued, 7 blocked, 0 running — 19 open**; the head clone reads **`a88a3d48…`**, identical |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-01T18:12:04Z`) |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** and fence(s) `operator:sparkrun-t1-20261201` |
| lease | **1 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,802 B, sha **`7f251bba…`**, mtime **`2026-12-01 04:42:07.937411055 -0500`** local) holds fence **`operator:sparkrun-t1-20261201`** on `.31`, `.32`, `.33`, `.34` (`fenced_at` `2026-12-01T09:42:07Z`, production Aneda 2.1.2 back online 2026-12-01, serve `753d2a04b1de84b8_b3eb49145c10` / image `059889ad4f56`) and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T18:12:02Z`–`2026-12-01T18:12:03Z`) written to `2026-12-01T181201Z.json` and composed on the base census `2026-12-01T09:48:02Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`a88a3d48…`**, and the landed rows from `git log --since=2026-12-01T09:48:02Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T18:12:02Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,109,222,400 B avail** (-82,731,008, fell) · **2,915,921,596,416 B used** (+82,731,008, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **486,712 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,513,240 kB** (+117,220), `Cached` **20,618,400 kB** (+143,760), `AnonPages` **715,692 kB** (-112,692)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T01:51:49.506501007-05:00 container exec_die 042d2`, newest `2026-12-01T03:19:41.731215582-05:00 container exec_die 042d2` |
| .31 | **fenced serve** — excluded from the research census | `2026-12-01T18:12:02Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **2**, `/v1/models` **200**, `/health` **200**<br>root **1,076,916,555,776 B avail** (-75,112,448, fell) · **2,750,114,263,040 B used** (+75,112,448, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **151,712 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **16,442,336 kB** (-71,496), `Cached` **2,171,244 kB** (+521,388), `AnonPages` **1,573,692 kB** (+143,216)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **5** in-window `exec`, oldest `2026-12-01T03:54:05.856527373-05:00 container destroy 3a74ac`, newest `2026-12-01T13:03:51.208001983-05:00 container exec_start: ta` |
| .32 | **fenced serve** — excluded from the research census | `2026-12-01T18:12:02Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,136,670,396,416 B avail** (-70,320,128, fell) · **2,690,360,307,712 B used** (+70,320,128, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **151,772 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **16,733,912 kB** (-130,328), `Cached` **1,776,756 kB** (+507,928), `AnonPages` **1,303,940 kB** (+196,884)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **3** in-window `exec`, oldest `2026-12-01T03:04:25.936231093-05:00 container exec_create: C`, newest `2026-12-01T13:03:47.691245757-05:00 container exec_die 7ab76` |
| .33 | **fenced serve** — excluded from the research census | `2026-12-01T18:12:03Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,072,458,489,856 B avail** (-70,344,704, fell) · **2,754,572,214,272 B used** (+70,344,704, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **151,774 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **16,693,392 kB** (-178,036), `Cached` **1,779,708 kB** (+506,268), `AnonPages` **1,361,160 kB** (+254,496)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **3** in-window `exec`, oldest `2026-12-01T03:04:25.827933216-05:00 container exec_create: C`, newest `2026-12-01T13:03:48.128166204-05:00 container exec_die 776e6` |
| .34 | **fenced serve** — excluded from the research census | `2026-12-01T18:12:03Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **945,897,668,608 B avail** (-70,361,088, fell) · **2,881,133,150,208 B used** (+70,361,088, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **151,775 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **16,631,784 kB** (-212,836), `Cached` **1,742,672 kB** (+510,636), `AnonPages` **1,398,452 kB** (+293,316)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **3** in-window `exec`, oldest `2026-12-01T03:57:36.213565011-05:00 network connect b9a36455`, newest `2026-12-01T13:03:48.658466171-05:00 container exec_die 2969b` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T18:12:03Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,741,755,904 B avail** (-71,790,592, fell) · **2,952,289,062,912 B used** (+71,790,592, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **486,731 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,226,464 kB** (+27,284), `Cached` **64,294,116 kB** (+118,208), `AnonPages` **145,456 kB** (-47,688)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **18** in-window `exec`, oldest `2026-11-30T23:14:25.905135413-05:00 image tag sha256:303302b`, newest `2026-12-01T13:10:29.744580031-05:00 container exec_die 804e6` |

## Work Queue
```mermaid
flowchart LR
  %% 7 blocked, 7 blocker edge(s), 12 drained by fleet campaign (queue mode) (1), session director (11)
  r1["fleet campaign (queue mode) · owns 1"]
  r2["session director · owns 11"]
  t1["ds4-fp4-kv-layout-sm121-port · queued"]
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
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Queued: Skill-Venus-Embedding-0.6B is a Qwen3-Embedding-0.6B fine-tune (apache-2.0), so the arm is a repo-id clone of the embed lane's qwen3 pooling recipe with readiness.inference false, scored against the base. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Queued: the pi-adapted Inkling-2-Mini LoRA (53.5 MB) serves via vLLM --enable-lora or the resident llama.cpp GGUF, then the 7-turn tool trial; the adapter names no base revision, so verify it binds the c9d02830 pin first. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Queued: Hy-MT3-30B-A3B (128 experts top-8, apache-2.0) opens a proposed mt lane as Q4_K_M GGUF on the resident llama.cpp image, then a 30-language sentence set scored against TransRubric-style reference rows. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Queued: Mistral-Multimodal-Embed-1B's custom mistral_contrastive code is in neither vLLM nor SGLang and TEI cannot load it, so the arm is a transformers 5.x dual-encoder script, first cell text-to-image retrieval on a fixed set. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | Queued: Ling-3.2-air (124B/5.5B active VL, FP8, 262k) boots TP4 on the card's day-0 dev-Ling-3.0-flash-VL image with NEXTN MTP; 30.1 GiB per node makes TP2 plausible but unproven; first cells are a d0 ladder plus one vision prompt. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | Queued: Kolibri-1.1 (75.1B/3.44B active FP8, 262k) has no arm64 image — plugin v2.0.0 needs vLLM 0.33, the resident nightly is 0.32.0rc1, the vendor GHCR is amd64-only — so build arm64 0.33 and boot TP1 at 131k first. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | Queued: LingSante-3.1-flash-MXFP4 (~560B/~25B active, 291.72 GiB) needs an SGLang image carrying the Humming MoE runner (0.1.12) and SGLANG_HUMMING_INPUT_QUANT_CONFIG; build it, boot TP4/EP4, then a medical smoke and d0 ladder. |
| `ds4-fp4-kv-layout-sm121-port` — DS4 1017 SM121: port the V41/V41_FP4 KV layout so fp4 KV is admissible — dtype is not a lever today, and sizing lies about fp4 | quartet | — | — | queued | Unblocked and queued: the engine boots healthy on the c3-reconciled base and V41/V41_FP4 is selectable (pool 912.25 B/full-token, 5.1 M tokens/rank); the 528/288 row-width line and a needle cell are still unmeasured. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | — From mad-science/PIN-CVE-AUDIT-20261201.md A3. Landed 2026-12-01: 13 upstream vllm/vllm-openai rows v0.32.0@befccf0e -> v0.33.0@d825baf9 (image vLLM 0.33.0, Pillow 13.0.0, torch 2.14.0+cu130). Closes CVE-2026-130684/130685/130686; CVE-2026-… (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-c-vllm-20261201/` |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | A2 landed: 16 v0.5.22(+cu130) rows on sglang v1.0.0@02dea6 (Pillow 13.0.0; closes the criticals + CVE-2026-111391/127222; ornith-35B probe ready) and 7 dev-cu13 nightlies on 1f2a1a; 6 custom-tag rows remain. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: nine arm64 rebuilds on CUDA 13.5 bases (aneda, picom, llama.cpp, kolibri, decision2), sglang >=0.5.23 for the dsv41 chain, the glm53 tensorfold base and tokio 1.53.3; each image owes a boot receipt, dsv41 last. |

## Completed Work
Window: commits since `2026-12-01T09:48:02Z` — the base census stamp, later than the 24 h start `2026-11-30T18:12:01Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 04:48 | `3845adf9` | Refresh the status board: a 2026-12-01T094801Z census |
| 12-01 13:10 | `79d943c5` | Clear the stale done->queued hold on ds4-fp4-kv-layout-sm121-port |
