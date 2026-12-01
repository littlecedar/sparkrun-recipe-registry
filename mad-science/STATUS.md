# Board
_Generated 2026-12-01 17:00 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T22:00:00Z`–`2026-12-01T22:00:02Z` (each node's own `date -u`) on the base census `2026-12-01T21:48:02Z`, **0 h 11 min 58 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `38d58741…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`38d5874112707cfb54d540c829115e9b2e935930e13ae1426d8f9f7bec3ee966`** read locally: **273 tasks: 255 done, 11 queued, 7 blocked, 0 running — 18 open**; the head clone reads **`38d58741…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **212 B**, mtime **`2026-12-01 16:30:58.518486068 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T22:00:00Z`–`2026-12-01T22:00:02Z`) written to `2026-12-01T220000Z.json` and composed on the base census `2026-12-01T21:48:02Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`38d58741…`**, and the landed rows from `git log --since=2026-12-01T21:48:02Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T22:00:00Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **852,418,965,504 B avail** (-17,488,097,280, fell) · **2,974,611,853,312 B used** (+17,488,097,280, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **500,391 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,151,420 kB** (+13,740,580), `Cached` **106,019,048 kB** (+550,580), `AnonPages` **848,348 kB** (-13,759,696)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T02:38:20.042252352-05:00 container destroy 3bae81`, newest `2026-12-01T15:51:00.334042293-05:00 container destroy fe52d5` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-01T22:00:01Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **929,616,453,632 B avail** (-17,330,425,856, fell) · **2,897,414,365,184 B used** (+17,330,425,856, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **165,391 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,085,036 kB** (+13,705,424), `Cached` **33,502,704 kB** (+25,270,696), `AnonPages` **172,688 kB** (-6,164,504)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **20** in-window `exec`, oldest `2026-12-01T15:54:28.841928138-05:00 container exec_die bb051`, newest `2026-12-01T16:51:02.994959781-05:00 container destroy ded85a` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-01T22:00:01Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **976,058,515,456 B avail** (-24,151,568,384, fell) · **2,850,972,188,672 B used** (+24,151,568,384, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **165,451 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,124,744 kB** (+130,348), `Cached` **30,031,572 kB** (+23,602,496), `AnonPages` **163,140 kB** (-34,936)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T16:04:10.236720458-05:00 container exec_start: ki`, newest `2026-12-01T16:47:56.342850235-05:00 container destroy 99f22a` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-01T22:00:01Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **908,034,957,312 B avail** (-24,400,609,280, fell) · **2,918,995,746,816 B used** (+24,400,609,280, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **165,452 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,108,604 kB** (-116,960), `Cached` **28,833,844 kB** (+20,655,636), `AnonPages` **173,484 kB** (-3,956)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **27** in-window `exec`, oldest `2026-12-01T15:22:14.079356103-05:00 container die a1bee232ea`, newest `2026-12-01T16:49:32.489521198-05:00 container destroy 79d705` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-01T22:00:02Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **814,680,817,664 B avail** (-22,249,644,032, fell) · **3,012,350,001,152 B used** (+22,249,644,032, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **165,454 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,119,864 kB** (+27,927,052), `Cached` **29,836,596 kB** (+28,223,928), `AnonPages` **188,544 kB** (-251,152)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **25** in-window `exec`, oldest `2026-12-01T15:19:27.689480853-05:00 container exec_die 8afb5`, newest `2026-12-01T16:49:22.600947969-05:00 container destroy 9cb5ba` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T22:00:02Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **848,506,044,416 B avail** (-12,840,488,960, fell) · **2,978,524,774,400 B used** (+12,840,488,960, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **500,410 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,101,516 kB** (-93,172), `Cached` **62,425,648 kB** (+347,872), `AnonPages` **220,816 kB** (+43,988)<br>ring **264** events all-types (+8), **0** in-window lifecycle and **42** in-window `exec`, oldest `2026-12-01T13:36:55.351358550-05:00 container exec_die 804e6`, newest `2026-12-01T16:59:44.380479972-05:00 container exec_die 804e6` |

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
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §6. Fine-tune of Qwen/Qwen3-Embedding-0.6B, 595,776,512 params F32 (2,394,589,855 B repo), 1,024-dim, apache-2.0. Same qwen3 pooling architecture as recipes/embed/qwen3-embedding-0.6b-vllm-b12x.ya… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/embed-skill-venus-embedding-0.6b-vllm/` |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §3. PEFT LoRA (53,507,400 B, plus an identical vllm/ copy) on thinkingmachines/Inkling-2-Mini; apache-2.0; the card reports +12.7 points on Terminal-Bench 2.1 at a 1 h budget. Two routes: vLLM --e… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/inkling-2-mini-pi-adapted-lora/` |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §4. 30,064,725,888 params, 48 layers, 128 experts top-8, configured 262,144 context (the card recommends max_context 8192 per call), 60,144,285,893 B BF16, apache-2.0. Both engines carry the archi… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/hy-mt3-30b-a3b-mt-q4km-llamacpp/` |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §2. 1.24B-param dual encoder (ViT 409M + spatio-temporal 50M + text 783M), 1,024-dim, 2,500,481,719 B, apache-2.0. model_type mistral_contrastive with custom modeling code; vLLM and SGLang carry n… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/embed-mistral-multimodal-embed-1b-transformers/` |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §7. 124B total / 5.5B active hybrid-linear MoE VL, 262,144 context, 129,299,950,046 B FP8 (120.42 GiB), MIT. The card's day-0 image lmsysorg/sglang:dev-Ling-3.0-flash-VL publishes an arm64 manifes… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/ling-3.2-air-tp4-sglang/` |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §1. New model, not a re-pin: model_type kolibri1_1 with 4:1 sliding-window-to-sparse attention; 77,556,017,718 B FP8 weights (72.23 GiB), 75.1B total / 3.44B active, 262,144 native context, apache… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/kolibri-1.1-fp8-vllm/` |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §5. ~560B total / ~25B active (294.3B stored params, 277.8B of them I8 packing MXFP4 pairs), 72 layers, 512 experts top-8, 262,144 context, 313,231,877,012 B (291.72 GiB), MIT. SGLang main carries… (full note: queue.json) — evidence: `head:~/benchmarks/model-arms-20261201/lingsante-3.1-flash-mxfp4-tp4-sglang/` |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: sensenova ref arm receipted after a readiness fix; kimi ref arm broken on 0.33.0 (transformers 5.20.2); TP=2 + 9 media arms still owe boots. |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | Boot-prove 2026-12-01: 6 v1.0.0 lanes receipted (engine reports sglang 1.0.0, chat answered); minimax-h3 statically broken on 1.0.0; 15 sglang lanes still owe boots. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | — Part 1 landed 2026-12-01 (2 of the nine builds). aneda 2.1.3: fork 9c474a0 (tokio 1.53.3) built on the CUDA 13.5.0 bases, manifest 815fdc15, fingerprint 9ee54829; booted by recipe file path on the quartet READY 42 s, model.slots 16 slots/4 … (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-d-rebuilds-20261201/` |

## Completed Work
Window: commits since `2026-12-01T21:48:02Z` — the base census stamp, later than the 24 h start `2026-11-30T22:00:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 16:48 | `1aae725f` | Refresh the status board: a 2026-12-01T214802Z census |
