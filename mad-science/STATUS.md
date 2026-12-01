# Board
_Generated 2026-12-01 04:12 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T09:12:01Z`–`2026-12-01T09:12:03Z` (each node's own `date -u`) on the base census `2026-12-01T09:01:02Z`, **0 h 10 min 59 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.34`, `.35`; `/v1/models` **200**, `/health` **200** on `.31` |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `569dddb4…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`569dddb4685684a2015770d3cfbf91a8270e7f6547ed5b55e7a8174ee8500703`** read locally: **273 tasks: 253 done, 13 queued, 7 blocked, 0 running — 20 open**; the head clone reads **`569dddb4…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **209 B**, mtime **`2026-12-01 02:12:03.241147320 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,335 B, sha **`46d60f55…`**, mtime **`2026-12-01 02:11:56.367107274 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T09:12:01Z`–`2026-12-01T09:12:03Z`) written to `2026-12-01T091200Z.json` and composed on the base census `2026-12-01T09:01:02Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`569dddb4…`**, and the landed rows from `git log --since=2026-12-01T09:01:02Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T09:12:01Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,191,924,736 B avail** (-6,029,312, fell) · **2,915,838,894,080 B used** (+6,029,312, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **454,312 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,355,656 kB** (+131,320), `Cached` **20,453,716 kB** (+24,984), `AnonPages` **833,460 kB** (-87,868)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T01:51:49.506501007-05:00 container exec_die 042d2`, newest `2026-12-01T03:19:41.731215582-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-01T09:12:01Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **2**, `/v1/models` **200**, `/health` **200**<br>root **1,103,510,892,544 B avail** (-925,696, fell) · **2,723,519,926,272 B used** (+925,696, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **119,311 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **16,516,340 kB** (-106,688,636), `Cached` **1,650,328 kB** (+806,680), `AnonPages` **1,435,196 kB** (+1,213,028)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **42** in-window `exec`, oldest `2026-12-01T03:03:55.570235500-05:00 container exec_create: C`, newest `2026-12-01T04:07:08.757592168-05:00 container exec_die 453b4` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-01T09:12:02Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,136,742,862,848 B avail** (-1,126,400, fell) · **2,690,287,841,280 B used** (+1,126,400, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **119,371 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **16,871,300 kB** (-106,367,692), `Cached` **1,266,408 kB** (+786,552), `AnonPages` **1,104,240 kB** (+887,668)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **28** in-window `exec`, oldest `2026-12-01T03:02:14.955364335-05:00 container exec_start: CM`, newest `2026-12-01T04:06:47.422391409-05:00 container exec_die e6cbd` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-01T09:12:02Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,072,530,968,576 B avail** (-1,142,784, fell) · **2,754,499,735,552 B used** (+1,142,784, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **119,373 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **16,864,224 kB** (-106,383,056), `Cached` **1,271,656 kB** (+790,976), `AnonPages` **1,106,848 kB** (+892,128)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **28** in-window `exec`, oldest `2026-12-01T03:02:14.887043436-05:00 container exec_start: CM`, newest `2026-12-01T04:06:47.452138982-05:00 container exec_die ba989` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-01T09:12:02Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **945,970,143,232 B avail** (+25,870,336, rose) · **2,881,060,675,584 B used** (-25,870,336, fell)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **119,374 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **16,858,776 kB** (+1,549,740), `Cached` **1,229,848 kB** (-2,134,164), `AnonPages` **1,105,484 kB** (-4,041,784)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **60** in-window `exec`, oldest `2026-12-01T03:07:19.791591851-05:00 container exec_die 521de`, newest `2026-12-01T04:06:47.451507984-05:00 container exec_die ade74` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T09:12:03Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,815,623,168 B avail** (-638,976, fell) · **2,952,215,195,648 B used** (+638,976, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **454,331 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,179,232 kB** (+84,248), `Cached` **61,174,544 kB** (+2,300), `AnonPages` **204,876 kB** (-17,324)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-11-30T22:11:21.365005501-05:00 network disconnect 32288`, newest `2026-12-01T03:27:48.942960499-05:00 container exec_die 804e6` |

## Work Queue
```mermaid
flowchart LR
  %% 7 blocked, 7 blocker edge(s), 13 drained by fleet campaign (queue mode) (1), session director (12)
  r1["fleet campaign (queue mode) · owns 1"]
  r2["session director · owns 12"]
  t1["ds4-aneda-stats-inflight · queued"]
  t2["ds4-fp4-kv-layout-sm121-port · queued"]
  t3["embed-mistral-multimodal-embed-1b · queued"]
  t4["embed-skill-venus-0.6b · queued"]
  t5["explore-kolibri-1.1-fp8 · queued"]
  t6["inkling-2-mini-pi-lora · queued"]
  t7["ling-3.2-air-tp4 · queued"]
  t8["ling-lingsante-3.1-flash-mxfp4 · queued"]
  t9["mt-hy-mt3-30b-a3b · queued"]
  t10["picom-census-checkpoint-retention · blocked"]
  t11["picom-census-dsml-loopguard · blocked"]
  t12["picom-census-end-early · blocked"]
  t13["picom-census-engram-io-wq · blocked"]
  t14["picom-census-image-prefix · blocked"]
  t15["picom-census-interleave · blocked"]
  t16["picom-census-memory-growth · blocked"]
  t17["picom-upstream-census · queued"]
  t18["pin-cve-b-sglang · queued"]
  t19["pin-cve-c-vllm · queued"]
  t20["pin-cve-d-rebuilds · queued"]
  t17 --> t10
  t17 --> t11
  t17 --> t12
  t17 --> t13
  t17 --> t14
  t17 --> t15
  t17 --> t16
  r1 -.-> t2
  r2 -.-> t1
  r2 -.-> t3
  r2 -.-> t4
  r2 -.-> t5
  r2 -.-> t6
  r2 -.-> t7
  r2 -.-> t8
  r2 -.-> t9
  r2 -.-> t17
  r2 -.-> t18
  r2 -.-> t19
  r2 -.-> t20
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
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Queued: Skill-Venus-Embedding-0.6B is a Qwen3-Embedding-0.6B fine-tune (apache-2.0), so the arm is a repo-id clone of the embed lane's qwen3 pooling recipe with readiness.inference false, scored against the base. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Queued: the pi-adapted Inkling-2-Mini LoRA (53.5 MB) serves via vLLM --enable-lora or the resident llama.cpp GGUF, then the 7-turn tool trial; the adapter names no base revision, so verify it binds the c9d02830 pin first. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Queued: Hy-MT3-30B-A3B (128 experts top-8, apache-2.0) opens a proposed mt lane as Q4_K_M GGUF on the resident llama.cpp image, then a 30-language sentence set scored against TransRubric-style reference rows. |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Queued: Mistral-Multimodal-Embed-1B's custom mistral_contrastive code is in neither vLLM nor SGLang and TEI cannot load it, so the arm is a transformers 5.x dual-encoder script, first cell text-to-image retrieval on a fixed set. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | Queued: Ling-3.2-air (124B/5.5B active VL, FP8, 262k) boots TP4 on the card's day-0 dev-Ling-3.0-flash-VL image with NEXTN MTP; 30.1 GiB per node makes TP2 plausible but unproven; first cells are a d0 ladder plus one vision prompt. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | Queued: Kolibri-1.1 (75.1B/3.44B active FP8, 262k) has no arm64 image — plugin v2.0.0 needs vLLM 0.33, the resident nightly is 0.32.0rc1, the vendor GHCR is amd64-only — so build arm64 0.33 and boot TP1 at 131k first. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | Queued: LingSante-3.1-flash-MXFP4 (~560B/~25B active, 291.72 GiB) needs an SGLang image carrying the Humming MoE runner (0.1.12) and SGLANG_HUMMING_INPUT_QUANT_CONFIG; build it, boot TP4/EP4, then a medical smoke and d0 ladder. |
| `ds4-fp4-kv-layout-sm121-port` — DS4 1017 SM121: port the V41/V41_FP4 KV layout so fp4 KV is admissible — dtype is not a lever today, and sizing lies about fp4 | quartet | ds4-fp4kv-engine-fix-non-c3 | — | queued | Unblocked and queued: the engine boots healthy on the c3-reconciled base and V41/V41_FP4 is selectable (pool 912.25 B/full-token, 5.1 M tokens/rank); the 528/288 row-width line and a needle cell are still unmeasured. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | Queued: v0.32.0's 13 rows move to v0.33.0 (fixes CVE-2026-130684/5/6; 139818 has no fix) and eugr-nightly/b12x to the 20261201 digest — digest-only, but each moved lane owes a boot receipt; ornith 0.29.1 and glm53-flash are urgent. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | A2 landed: 16 v0.5.22(+cu130) rows on sglang v1.0.0@02dea6 (Pillow 13.0.0; closes the criticals + CVE-2026-111391/127222; ornith-35B probe ready) and 7 dev-cu13 nightlies on 1f2a1a; 6 custom-tag rows remain. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: nine arm64 rebuilds on CUDA 13.5 bases (aneda, picom, llama.cpp, kolibri, decision2), sglang >=0.5.23 for the dsv41 chain, the glm53 tensorfold base and tokio 1.53.3; each image owes a boot receipt, dsv41 last. |

## Completed Work
Window: commits since `2026-12-01T09:01:02Z` — the base census stamp, later than the 24 h start `2026-11-30T09:12:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 04:01 | `6bba2c66` | Refresh the status board: a 2026-12-01T090102Z census |
| 12-01 04:11 | `f6896d6c` | Move the sglang pins to v1.0.0 and the 20261201 dev digest |
