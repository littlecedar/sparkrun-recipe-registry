# Board
_Generated 2026-12-01 15:00 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T20:00:00Z`–`2026-12-01T20:00:02Z` (each node's own `date -u`) on the base census `2026-12-01T19:36:01Z`, **0 h 23 min 59 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `ebd0f071…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`ebd0f07199f37ef39d76f2083ad5c9a0ca1eee3b8100bc52f87b2022a3599cc8`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`ebd0f071…`**, identical |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-01T20:00:03Z`) |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** and fence(s) `operator:sparkrun-t1-20261201` |
| lease | **1 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,802 B, sha **`7f251bba…`**, mtime **`2026-12-01 04:42:07.937411055 -0500`** local) holds fence **`operator:sparkrun-t1-20261201`** on `.31`, `.32`, `.33`, `.34` (`fenced_at` `2026-12-01T09:42:07Z`, production Aneda 2.1.2 back online 2026-12-01, serve `753d2a04b1de84b8_b3eb49145c10` / image `059889ad4f56`) and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T20:00:00Z`–`2026-12-01T20:00:02Z`) written to `2026-12-01T200000Z.json` and composed on the base census `2026-12-01T19:36:01Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`ebd0f071…`**, and the landed rows from `git log --since=2026-12-01T19:36:01Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T20:00:00Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **910,998,900,736 B avail** (-6,569,984, fell) · **2,916,031,918,080 B used** (+6,569,984, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **493,191 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,405,976 kB** (+55,760), `Cached` **19,236,708 kB** (-48,926,308), `AnonPages` **808,256 kB** (-32,572)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **33** in-window `exec`, oldest `2026-12-01T02:38:16.804639172-05:00 container die b0e019ffaa`, newest `2026-12-01T14:53:51.208260861-05:00 container exec_die 042d2` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-01T20:00:01Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,076,886,753,280 B avail** (-11,223,040, fell) · **2,750,144,065,536 B used** (+11,223,040, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **158,191 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,071,080 kB** (-2,864), `Cached` **14,097,984 kB** (+3,034,016), `AnonPages` **219,020 kB** (-12,644)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **223** in-window `exec`, oldest `2026-12-01T14:33:22.386374483-05:00 container exec_start: CM`, newest `2026-12-01T14:53:47.157814825-05:00 container destroy 512049` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-01T20:00:01Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,136,648,933,376 B avail** (-2,785,280, fell) · **2,690,381,770,752 B used** (+2,785,280, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **158,251 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,150,100 kB** (+33,980), `Cached` **12,256,292 kB** (+218,212), `AnonPages` **218,848 kB** (-10,352)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **211** in-window `exec`, oldest `2026-12-01T14:32:42.214198763-05:00 container exec_create: C`, newest `2026-12-01T14:53:47.208724062-05:00 container destroy dc45ac` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-01T20:00:01Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,072,437,035,008 B avail** (-2,781,184, fell) · **2,754,593,669,120 B used** (+2,781,184, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **158,252 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,113,620 kB** (+19,776), `Cached` **12,036,152 kB** (-3,373,536), `AnonPages` **219,240 kB** (-11,080)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **211** in-window `exec`, oldest `2026-12-01T14:32:41.996493752-05:00 container exec_create: C`, newest `2026-12-01T14:53:47.386387262-05:00 container destroy e31e2d` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-01T20:00:02Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **945,876,160,512 B avail** (-2,797,568, fell) · **2,881,154,658,304 B used** (+2,797,568, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **158,254 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,015,612 kB** (-67,772), `Cached` **12,814,052 kB** (-1,740,736), `AnonPages` **217,516 kB** (-6,948)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **211** in-window `exec`, oldest `2026-12-01T14:32:37.501266592-05:00 container exec_create: C`, newest `2026-12-01T14:53:47.448310603-05:00 container destroy 0c14cd` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T20:00:02Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,692,333,568 B avail** (-5,349,376, fell) · **2,952,338,485,248 B used** (+5,349,376, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **493,210 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **121,710,688 kB** (-455,436), `Cached` **61,357,292 kB** (-186,944), `AnonPages` **371,760 kB** (+166,176)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **29** in-window `exec`, oldest `2026-12-01T13:20:17.176623856-05:00 container exec_die 804e6`, newest `2026-12-01T14:59:10.924809575-05:00 container exec_start: ba` |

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
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | — From mad-science/PIN-CVE-AUDIT-20261201.md A3. Landed 2026-12-01: 13 upstream vllm/vllm-openai rows v0.32.0@befccf0e -> v0.33.0@d825baf9 (image vLLM 0.33.0, Pillow 13.0.0, torch 2.14.0+cu130). Closes CVE-2026-130684/130685/130686; CVE-2026-… (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-c-vllm-20261201/` |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | A2 landed: 16 v0.5.22(+cu130) rows on sglang v1.0.0@02dea6 (Pillow 13.0.0; closes the criticals + CVE-2026-111391/127222; ornith-35B probe ready) and 7 dev-cu13 nightlies on 1f2a1a; 6 custom-tag rows remain. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: nine arm64 rebuilds on CUDA 13.5 bases (aneda, picom, llama.cpp, kolibri, decision2), sglang >=0.5.23 for the dsv41 chain, the glm53 tensorfold base and tokio 1.53.3; each image owes a boot receipt, dsv41 last. |

## Completed Work
Window: commits since `2026-12-01T19:36:01Z` — the base census stamp, later than the 24 h start `2026-11-30T20:00:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 14:36 | `eb59ef6b` | Refresh the status board: a 2026-12-01T193600Z census |
| 12-01 14:39 | `23d97650` | Measure the FP-4 KV acceptance: rows priced, long-prompt decode crashes |
| 12-01 14:55 | `8f2603be` | Retarget the FP4-KV adapter's block-verify builder to the tree's symbol |
| 12-01 14:56 | `b9a57c1d` | Drop the superseded queue lines the retarget commit doubled |
