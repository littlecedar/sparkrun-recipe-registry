# Board
_Generated 2026-12-01 03:02 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T08:02:14Z`–`2026-12-01T08:02:16Z` (each node's own `date -u`) on the base census `2026-12-01T08:00:00Z`, **0 h 2 min 14 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.34`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `9c11b895…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`9c11b895f43b4fba05629f625ffe1015ebe967a7165f3a4744e5544b34314cf6`** read locally: **273 tasks: 252 done, 13 queued, 8 blocked, 0 running — 21 open**; the head clone reads **`8cee4e94…`**, **differs** |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **209 B**, mtime **`2026-12-01 02:12:03.241147320 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,335 B, sha **`46d60f55…`**, mtime **`2026-12-01 02:11:56.367107274 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T08:02:14Z`–`2026-12-01T08:02:16Z`) written to `2026-12-01T080213Z.json` and composed on the base census `2026-12-01T08:00:00Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`9c11b895…`**, and the landed rows from `git log --since=2026-12-01T08:00:00Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T08:02:14Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,283,896,320 B avail** (-344,064, fell) · **2,915,746,922,496 B used** (+344,064, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **450,124 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,298,532 kB** (-7,804), `Cached` **19,616,608 kB** (+408,088), `AnonPages` **906,348 kB** (+2,788)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-11-30T21:26:27.095207059-05:00 container exec_start: ba`, newest `2026-12-01T02:51:34.415151631-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-01T08:02:14Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,103,556,538,368 B avail** (-258,048, fell) · **2,723,474,280,448 B used** (+258,048, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **115,124 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **118,002,244 kB** (+92,606,572), `Cached` **2,006,792 kB** (-9,222,268), `AnonPages` **4,597,008 kB** (-2,085,424)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **118** in-window `exec`, oldest `2026-12-01T02:56:36.802355286-05:00 container exec_create: C`, newest `2026-12-01T03:02:09.741962332-05:00 container exec_start: CM` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-01T08:02:14Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,136,781,479,936 B avail** (-155,648, fell) · **2,690,249,224,192 B used** (+155,648, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **115,184 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **121,713,552 kB** (+95,028,152), `Cached` **1,578,804 kB** (-11,306,992), `AnonPages` **1,603,740 kB** (-3,904,820)<br>ring **254** events all-types (-2), **0** in-window lifecycle and **91** in-window `exec`, oldest `2026-12-01T02:55:56.344579660-05:00 container exec_create: C`, newest `2026-12-01T03:02:09.916182679-05:00 container exec_start: CM` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-01T08:02:15Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,072,569,597,952 B avail** (-196,608, fell) · **2,754,461,106,176 B used** (+196,608, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **115,186 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **121,675,864 kB** (+94,854,656), `Cached` **1,577,152 kB** (-11,216,124), `AnonPages` **1,653,808 kB** (-3,693,836)<br>ring **256** events all-types (+3), **0** in-window lifecycle and **93** in-window `exec`, oldest `2026-12-01T02:55:56.248145052-05:00 container exec_create: C`, newest `2026-12-01T03:02:14.887043436-05:00 container exec_start: CM` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-01T08:02:15Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **978,680,885,248 B avail** (-139,264, fell) · **2,848,349,933,568 B used** (+139,264, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **115,187 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **121,663,208 kB** (+94,846,192), `Cached` **1,581,640 kB** (-16,990,496), `AnonPages` **1,681,780 kB** (-3,688,168)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **93** in-window `exec`, oldest `2026-12-01T02:55:56.227962133-05:00 container exec_create: C`, newest `2026-12-01T03:02:14.833668342-05:00 container exec_start: CM` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T08:02:16Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,745,765,888 B avail** (+32,301,056, rose) · **2,952,285,052,928 B used** (-32,301,056, fell)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **450,144 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,127,580 kB** (+23,060), `Cached` **83,002,780 kB** (+279,876), `AnonPages` **211,612 kB** (-42,492)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-11-30T22:10:59.169368829-05:00 network disconnect 32288`, newest `2026-12-01T02:51:03.731859714-05:00 image pull littlecedar/d` |

## Work Queue
```mermaid
flowchart LR
  %% 8 blocked, 8 blocker edge(s), 13 drained by session director (13)
  r1["session director · owns 13"]
  t1["ds4-aneda-stats-inflight · queued"]
  t2["ds4-fp4-kv-layout-sm121-port · blocked"]
  t3["ds4-fp4kv-engine-fix-non-c3 · queued"]
  t4["embed-mistral-multimodal-embed-1b · queued"]
  t5["embed-skill-venus-0.6b · queued"]
  t6["explore-kolibri-1.1-fp8 · queued"]
  t7["inkling-2-mini-pi-lora · queued"]
  t8["ling-3.2-air-tp4 · queued"]
  t9["ling-lingsante-3.1-flash-mxfp4 · queued"]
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
  t3 --> t2
  t18 --> t11
  t18 --> t12
  t18 --> t13
  t18 --> t14
  t18 --> t15
  t18 --> t16
  t18 --> t17
  r1 -.-> t1
  r1 -.-> t3
  r1 -.-> t4
  r1 -.-> t5
  r1 -.-> t6
  r1 -.-> t7
  r1 -.-> t8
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
| `ds4-aneda-stats-inflight` — Aneda engine: emit the interval's average requests in flight (inflight=%.2f) on the stats: line | single | — | — | queued | Queued: aneda's jobs metric was the interval's served total, not a gauge; the patch adds a time-weighted inflight=%.2f to the rank-0 stats line, then rebuild/repin both arms and verify under long and concurrent requests. |
| `ds4-fp4kv-engine-fix-non-c3` — Rebuild the FP4-KV image on a non-c3 base or adapt the recipe for the c3 tree | — | — | ds4-fp4-kv-layout-sm121-port | queued | Queued: three boots failed on the c3 base — dsv4.wo_a_bf16 is missing (renamed wo_a) and DeepseekV41Config is not an HF AutoModel class; next is a rebuild on a non-c3 stock sglang base or a C3_EXCLUDES-patched recipe. |
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Queued: Skill-Venus-Embedding-0.6B is a Qwen3-Embedding-0.6B fine-tune (apache-2.0), so the arm is a repo-id clone of the embed lane's qwen3 pooling recipe with readiness.inference false, scored against the base. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Queued: the pi-adapted Inkling-2-Mini LoRA (53.5 MB) serves via vLLM --enable-lora or the resident llama.cpp GGUF, then the 7-turn tool trial; the adapter names no base revision, so verify it binds the c9d02830 pin first. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Queued: Hy-MT3-30B-A3B (128 experts top-8, apache-2.0) opens a proposed mt lane as Q4_K_M GGUF on the resident llama.cpp image, then a 30-language sentence set scored against TransRubric-style reference rows. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Queued: Mistral-Multimodal-Embed-1B's custom mistral_contrastive code is in neither vLLM nor SGLang and TEI cannot load it, so the arm is a transformers 5.x dual-encoder script, first cell text-to-image retrieval on a fixed set. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | Queued: Ling-3.2-air (124B/5.5B active VL, FP8, 262k) boots TP4 on the card's day-0 dev-Ling-3.0-flash-VL image with NEXTN MTP; 30.1 GiB per node makes TP2 plausible but unproven; first cells are a d0 ladder plus one vision prompt. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | Queued: Kolibri-1.1 (75.1B/3.44B active FP8, 262k) has no arm64 image — plugin v2.0.0 needs vLLM 0.33, the resident nightly is 0.32.0rc1, the vendor GHCR is amd64-only — so build arm64 0.33 and boot TP1 at 131k first. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | Queued: LingSante-3.1-flash-MXFP4 (~560B/~25B active, 291.72 GiB) needs an SGLang image carrying the Humming MoE runner (0.1.12) and SGLANG_HUMMING_INPUT_QUANT_CONFIG; build it, boot TP4/EP4, then a medical smoke and d0 ladder. |
| `ds4-fp4-kv-layout-sm121-port` — DS4 1017 SM121: port the V41/V41_FP4 KV layout so fp4 KV is admissible — dtype is not a lever today, and sizing lies about fp4 | quartet | ds4-fp4kv-engine-fix-non-c3 | — | blocked | Blocked: the V41_FP4 KV-layout port landed (9d2c2166) and the image is pushed (aneda@b5de5272), but the quartet boot that validates 528/288 B/token and a needle cell has not run. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | Queued: v0.32.0's 13 rows move to v0.33.0 (fixes CVE-2026-130684/5/6; 139818 has no fix) and eugr-nightly/b12x to the 20261201 digest — digest-only, but each moved lane owes a boot receipt; ornith 0.29.1 and glm53-flash are urgent. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | Queued: 29 sglang pins move digest-only — v0.5.22's 16 rows to v0.5.23 or v1.0.0 (v1.0.0 clears the pre-0.5.22 set at major-version risk), 13 dev-* rows to 1f2a1a575a42 — each moved lane owing a boot receipt. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: nine arm64 rebuilds on CUDA 13.5 bases (aneda, picom, llama.cpp, kolibri, decision2), sglang >=0.5.23 for the dsv41 chain, the glm53 tensorfold base and tokio 1.53.3; each image owes a boot receipt, dsv41 last. |

## Completed Work
Window: commits since `2026-12-01T08:00:00Z` — the base census stamp, later than the 24 h start `2026-11-30T08:02:13Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 03:00 | `d570f328` | Refresh the status board: a 2026-12-01T080000Z census |
| 12-01 03:01 | `aa529cb8` | Skip the FlashInfer autotune and cap the decode capture at 10 rows |
