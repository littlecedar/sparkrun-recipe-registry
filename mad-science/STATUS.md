# Board
_Generated 2026-12-02 00:48 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-02T05:48:02Z`–`2026-12-02T05:48:04Z` (each node's own `date -u`) on the base census `2026-12-02T05:36:01Z`, **0 h 12 min 1 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `b5bde0a3…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`b5bde0a3118e552ab8c7c0f166db37b3fe9992221be2e6401f9f0c2420de03dc`** read locally: **278 tasks: 256 done, 13 queued, 9 blocked, 0 running — 22 open**; the head clone reads **`b5bde0a3…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **180 B**, mtime **`2026-12-01 18:50:43.544293696 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,070 B, sha **`8625e41d…`**, mtime **`2026-12-01 16:30:54.573675086 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-02T05:48:02Z`–`2026-12-02T05:48:04Z`) written to `2026-12-02T054802Z.json` and composed on the base census `2026-12-02T05:36:01Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`b5bde0a3…`**, and the landed rows from `git log` over the 24 h before this census |
| .30 | **live containers** — 1 running, research accounting | `2026-12-02T05:48:02Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **768,627,683,328 B avail** (-92,971,008, fell) · **3,058,403,135,488 B used** (+92,971,008, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **528,473 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **120,984,440 kB** (-527,852), `Cached` **29,652,540 kB** (+103,368), `AnonPages` **704,532 kB** (-22,956)<br>ring **284** events all-types (+28), **0** in-window lifecycle and **78** in-window `exec`, oldest `2026-12-01T23:22:49.135352330-05:00 container create e31c067`, newest `2026-12-02T00:47:53.859175804-05:00 container exec_die 042d2` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-02T05:48:03Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **866,552,537,088 B avail** (-786,432, fell) · **2,960,478,281,728 B used** (+786,432, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **193,473 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,149,144 kB** (+23,652), `Cached` **22,270,936 kB** (+2,448), `AnonPages` **155,112 kB** (-504)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T23:41:27.762309920-05:00 container exec_die 75ab0`, newest `2026-12-02T00:05:11.249542721-05:00 container destroy 381358` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-02T05:48:03Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **915,644,436,480 B avail** (-765,952, fell) · **2,911,386,267,648 B used** (+765,952, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **193,533 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,183,360 kB** (+21,556), `Cached` **24,365,208 kB** (+2,216), `AnonPages` **144,624 kB** (-1,564)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T23:39:35.287806225-05:00 container exec_start: sh`, newest `2026-12-02T00:04:21.398981729-05:00 container destroy 2db8fa` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-02T05:48:04Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **808,867,303,424 B avail** (-724,992, fell) · **3,018,163,400,704 B used** (+724,992, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **193,534 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,175,296 kB** (+2,916), `Cached` **21,401,144 kB** (+2,188), `AnonPages` **132,916 kB** (-1,300)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-01T23:39:35.715605971-05:00 container exec_start: sh`, newest `2026-12-02T00:04:21.445683710-05:00 container destroy 3effd4` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-02T05:48:04Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **682,233,397,248 B avail** (-1,019,904, fell) · **3,144,797,421,568 B used** (+1,019,904, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **193,536 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,160,888 kB** (+49,507,832), `Cached` **48,607,492 kB** (+23,328), `AnonPages` **133,544 kB** (-3,912,272)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **24** in-window `exec`, oldest `2026-12-01T23:56:40.594345241-05:00 container exec_start: sh`, newest `2026-12-02T00:42:22.502506962-05:00 container destroy 721fc8` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-02T05:48:04Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **777,058,238,464 B avail** (-5,275,648, fell) · **3,049,972,580,352 B used** (+5,275,648, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **528,492 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **61,956,896 kB** (-59,075,032), `Cached` **38,824,280 kB** (+10,104), `AnonPages` **485,396 kB** (+197,104)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **51** in-window `exec`, oldest `2026-12-02T00:16:03.533308064-05:00 container exec_start: ba`, newest `2026-12-02T00:47:49.409468057-05:00 container exec_start: ba` |

## Work Queue
```mermaid
flowchart LR
  %% 9 blocked, 10 blocker edge(s), 12 drained by fleet campaign (queue mode) (1), session director (11)
  r1["fleet campaign (queue mode) · drains 1"]
  r2["session director · drains 11"]
  t1["bailing-nextn-draft-init · queued"]
  t2["embed-mistral-multimodal-embed-1b · queued"]
  t3["embed-skill-venus-0.6b · queued"]
  t4["explore-kolibri-1.1-fp8 · blocked"]
  t5["inkling-2-mini-pi-lora · queued"]
  t6["kolibri-sm121-sparse-kernels · queued"]
  t7["ling-3.2-air-tp4 · queued"]
  t8["ling-lingsante-3.1-flash-mxfp4 · blocked"]
  t9["lingsante-humming-graph-capture · queued"]
  t10["media-idol-3dgs-boot-mirror · queued"]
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
  t1 --> t7
  t6 --> t4
  t9 --> t8
  t19 --> t12
  t19 --> t13
  t19 --> t14
  t19 --> t15
  t19 --> t16
  t19 --> t17
  t19 --> t18
  r1 -.-> t10
  r2 -.-> t1
  r2 -.-> t2
  r2 -.-> t3
  r2 -.-> t5
  r2 -.-> t6
  r2 -.-> t9
  r2 -.-> t11
  r2 -.-> t19
  r2 -.-> t20
  r2 -.-> t21
  r2 -.-> t22
  classDef no-recorded-edge stroke-dasharray: 4 3
```

| job | node cost | blockers | holds | status | summary |
|---|---|---|---|---|---|
| `picom-upstream-census` — Picom upstream census: re-read tags, PRs and issues and refresh the disposition table | — | — | picom-census-interleave, picom-census-checkpoint-retention, picom-census-image-prefix, picom-census-dsml-loopguard, picom-census-engram-io-wq, picom-census-memory-growth, picom-census-end-early | queued | Standing monitor (event-triggered): the 2026-12-02 census check fired on PR #51 and #22/#24 closing into #28; all skipped, no new tag or issue, no deferral reopened. |
| `picom-census-image-prefix` — Picom: measure engine image-prefix reuse before building the #9/#41 patch | quartet | picom-upstream-census | — | blocked | Blocked: the #9/#41 image-prefix question waits on one pin boot — two identical image+text turns then a one-pixel change, reading the engine prefix-hit figure from event=stats — before any build. |
| `picom-census-checkpoint-retention` — Picom: audit the 13 checkpoint-retention patches against our launcher before adopting any | — | picom-upstream-census | — | blocked | Blocked: a ~2 h read-only audit of the 13 checkpoint-retention patches (#21-#34) against our aneda launcher is pending; we own restarts and front.table survives, so most of the family may have no user. |
| `picom-census-end-early` — Picom: re-read DSGB10_END_EARLY at the next tag, then one boot with the knob on | quartet | picom-upstream-census | — | blocked | Blocked: DSGB10_END_EARLY (commit 147a984) must be re-read at the next tag, then one boot with the knob on plus a C16 cell and the greedy set decides it; no build now. |
| `picom-census-engram-io-wq` — Picom: trial Engram io-wq (#37) once the io_uring machine change is acceptable | quartet | picom-upstream-census | — | blocked | Blocked: the Engram io-wq probe (#37) needs a fleet-wide io_uring machine change (enable-io-uring.py, reverted after) plus one C1/C16 boot cell, and stays parked until that change is acceptable at all. |
| `picom-census-memory-growth` — Picom: measure per-rank memory growth under repeats against v2's 4 GiB cache cap | quartet | picom-upstream-census | — | blocked | Blocked: one boot — a 1M-token prompt then repeats, sampling each rank's MemAvailable every 5 s — checks whether per-rank memory plateaus inside v2's 4 GiB n-gram cache cap or climbs unbounded. |
| `picom-census-dsml-loopguard` — Picom: apply-check the DSML/LoopGuard patches, then boot the malformed-DSML fixture after #7 | quartet | picom-upstream-census | — | blocked | Blocked: a zero-boot git apply --check of the DSML/LoopGuard patches can run now, but the deciding build and boot with the malformed-DSML fixture wait on #7's replacement. |
| `picom-census-interleave` — Picom: decide whether interleaving prefill with decode helps a running decode | quartet | picom-upstream-census | — | blocked | Blocked: one build plus one boot decides whether a 131,072-token cold prefill issued during a C1 decode helps the running decode or only the waiter, over 5 runs against the pin's same cell. |
| `bailing-nextn-draft-init` — Ling-3.2-air: NEXTN draft init calls get_embed_and_head missing on the VL class | — | — | ling-3.2-air-tp4 | queued | Blocked past the accessor: the vendor tree drafts this model as a second full VL class (two 1074+333-tensor loads), then dies on get_embed_and_head. Needs a VL->NextN draft rewrite in model_config; the arm serves without NEXTN. |
| `kolibri-sm121-sparse-kernels` — Kolibri-1.1: vendor sparse-attention kernels reject sm_121 (GB10) | — | — | explore-kolibri-1.1-fp8 | queued | Needs upstream: refusal is a hard ValueError at aleph_alpha_inference/model/vllm_model.py:255 (:294 at init), no flag; the non-Blackwell mma.sync branch and FA4's sm_121 SM80-class forward exist, but only SM90 was validated. |
| `lingsante-humming-graph-capture` — LingSante-3.1: Humming decode CUDA graph capture fails shape check (32 != 448) | — | — | ling-lingsante-3.1-flash-mxfp4 | queued | Capture and eager both fail the Humming row check at 8 x 4 rows (the draft width): 32 != 448 in capture, 32 != 48 on a 6-token prefill. The 16-row ceiling is a no-op; next is --speculative-algorithm off or a vendor fix. |
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.39 GB, sha256 verified) and the arm served /v1/embeddings at 1,024 dims on `.31`; rates and retrieval quality still unmeasured. |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | Boot-proven 2026-12-01: merged Q8_0 GGUF (27.82 GB) and the adapter staged, and `.34` answered a chat turn (content READY) from the cached `-hf`; Terminal-Bench delta unmeasured. |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | Boot-proven 2026-12-01: Q4_K_M GGUF (19.5 GB) staged and `.33` answered a chat turn (READY, finish stop); the 30-language sentence set is the next step. |
| `media-idol-3dgs-boot-mirror` — Idol 3DGS boot on the gate-free DINOv3 mirror: .ply 3DGS header + Gaussian count + wall, one node | single | — | — | queued | — READY pending a node, not blocked: the encoder gate is gone. DINOv3 now comes from the gate-free public mirror bschooled/dinov3-vith16plus-pretrain-lvd1689m @ 13ba4c856a65d794825216e8e38d88e59c0210c4 staged in the pool 2026-12-01 (3.13 GiB)… (full note: queue.json) — evidence: `pool /mnt/beegfs/huggingface/hub/models--bschooled--dinov3-vith16plus-pretrain-lvd1689m/snapshots/13ba4c85…/model.safetensors sha256 3e1d4d18… (3,362,432,800 B); head:~/benchmarks/cache-prefill-20261201/{log-dinov3.log,log-flux2vae.log,sha256-dinov3.txt}` |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | Boot-proven 2026-12-01: body staged (2.50 GB) and the arm served /v1/embeddings at 1,024 dims on `.32` — the tokenizer error was the stub, not the venv; retrieval and throughput unmeasured. |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | bailing-nextn-draft-init | — | queued | NEXTN proven unavailable (draft = duplicate VL model); NEXTN-off boot clears weights (306 s) and a 3.92M-token KV, then dies in warmup on text_config.image_patch_token missing in bailing_mrope.py:219. Next: config override or text-only. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | kolibri-sm121-sparse-kernels | — | blocked | Static read: the sm_121 refusal is a hard ValueError, not an assert — aleph_alpha_inference/model/vllm_model.py:255, called at init :294; no dense fallback, no flag (config forces FLASH_ATTN v4). Needs upstream. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | lingsante-humming-graph-capture | — | blocked | Blocked: both cheap escapes are measured dead — a 16-row capture ceiling is a no-op (list already capped at 14) and graphs-off reaches READY but the first request dies in eager on the same Humming check (32 != 48). Vendor fix or NEXTN off. |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | — Boot-prove 2026-12-01/02: the part-1 receipts stand (sensenova PASS, kimi broken on transformers 5.20.2). The part-2 window closed before the 9 media script arms and the TP=2 probe could run - renders, smoke scripts (audio8 POST /v1/audio/s… (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-c-vllm-20261201/ (probe); head:~/benchmarks/pin-cve-boot-20261201/ (per-arm boot-prove); head:~/benchmarks/media-boot-20261202/ (media tail + TP=2 receipts); head:~/benchmarks/ornith-fork-20261202/ (397B eugr read-only half)` |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | queued - 8 v1.0.0 and 7 dev-cu13 lanes boot-proven; the minimax H3 'break' was a help-only false positive and it now boots on 1.0 with a real t2va clip (200 s, 46.6 GiB); pi-LoRA's 262k context overruns its KV pool. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | Queued: Pin/CVE phase D has 2 of 9 builds landed — aneda 2.1.3 and picom rebuilt on CUDA 13.5 bases, both booted READY (42 s, 119 s) and stopped clean — leaving the llama.cpp, dsv41 chain, glm53, kolibri and decision2 rebuilds. |

## Completed Work
Window: commits since `2026-12-01T05:48:02Z` — the 24 h before this census, newest first.

| time ET | commit | one clause |
|---|---|---|
| 12-02 00:42 | `f8db026e` | Record the minimax H3 boot on SGLang 1.0: one real t2va clip |
| 12-02 00:12 | `3f9115dc` | Refresh the status board: a 2026-12-02T051201Z census |
| 12-02 00:05 | `60097a98` | Record Ling-3.2-air's next gate: the mrope builder has no image_patch_token |
| 12-02 00:02 | `52fda102` | Finish the re-taken strict snapshot: 127 recipes, 72 finding rows |
| 12-02 00:00 | `f0a77996` | Refresh the status board: a 2026-12-02T050000Z census |
| 12-01 23:58 | `57414158` | Add the LingSante decode-graphs-off variant that still cannot serve |
| 12-01 23:58 | `812457c4` | Boot Ling-3.2-air without NEXTN: the pinned tree drafts a duplicate VL model |
| 12-01 23:48 | `709b2aa5` | Refresh the status board: a 2026-12-02T044800Z census |
| 12-01 23:40 | `6cca16de` | Rewrite the minimax H3 arm for SGLang 1.0 and correct its audit row |
| 12-01 23:35 | `1a813229` | Refresh the status board: a 2026-12-02T043501Z census |
| 12-01 23:34 | `e5e83bd4` | Publish the board only when the register moves or an hour has passed |
| 12-01 23:24 | `7de6c258` | Refresh the status board: a 2026-12-02T042402Z census |
| 12-01 23:19 | `373f4ced` | Warn that hf download --local-dir is not an offline cache probe |
| 12-01 23:19 | `150b8ed7` | Confirm the ornith fork's free-string flags in the image's own source |
| 12-01 23:18 | `2a06bb36` | Stage the DINOv3 mirror in the pool and gate the idol arm on it |
| 12-01 23:17 | `ca2b2fd0` | Record the ornith 397B read-only half: 21/21 flags defined, boot needs 4 ranks |
| 12-01 23:12 | `2797d32f` | Record the Kolibri sm_121 refusal as a hard vendor ValueError |
| 12-01 23:12 | `4f632664` | Refresh the status board: a 2026-12-02T041202Z census |
| 12-01 23:09 | `8c7b66bb` | Record the 2026-12-02 Picom upstream census pass |
| 12-01 23:04 | `b2c84798` | Refresh the status board: a 2026-12-02T040444Z census |
| 12-01 23:01 | `c7ad1178` | Record the LoRA boot: it serves and selects, but 262k does not fit |
| 12-01 23:00 | `4e21f29c` | Refresh the status board: a 2026-12-02T040000Z census |
| 12-01 22:48 | `19b1f444` | Refresh the status board: a 2026-12-02T034801Z census |
| 12-01 22:43 | `9c515e98` | Boot the two fastsafetensors-blocked SGLang arms; both match the upstream form |
| 12-01 22:36 | `65cb84f5` | Refresh the status board: a 2026-12-02T033601Z census |
| 12-01 22:29 | `f8c6bf96` | say what actually blocks the three built arms now the packages pull |
| 12-01 22:29 | `31b56ffc` | Refresh the status board: a 2026-12-02T032902Z census |
| 12-01 22:28 | `11cda93a` | drop the stale duplicate register lines the two selective commits left behind |
| 12-01 22:27 | `b32234d2` | Boot-prove the media arms and Laguna TP=2; fix the Qwen flashinfer cache |
| 12-01 22:27 | `217d460a` | mark the GHCR visibility ask done now that all three packages are public |
| 12-01 22:27 | `9868de69` | drop the three GHCR holds now that the packages resolve anonymously |
| 12-01 22:24 | `fc58e9a9` | Refresh the status board: a 2026-12-02T032401Z census |
| 12-01 22:12 | `020648c3` | Refresh the status board: a 2026-12-02T031201Z census |
| 12-01 22:03 | `a53a329d` | Refresh the status board: a 2026-12-02T030311Z census |
| 12-01 22:00 | `6059a341` | Refresh the status board: a 2026-12-02T030000Z census |
| 12-01 21:48 | `3a80e3a3` | Refresh the status board: a 2026-12-02T024800Z census |
| 12-01 21:36 | `9d111503` | Refresh the status board: a 2026-12-02T023601Z census |
| 12-01 21:24 | `e4b49841` | Refresh the status board: a 2026-12-02T022401Z census |
| 12-01 21:21 | `54435c4a` | Point the GHCR visibility ask at ViBoard thread t94 with full URLs |
| 12-01 21:17 | `5746f29d` | Correct the stated suite total to one line per count |
| 12-01 21:16 | `d0e17c5e` | State the suite total the new fastsafetensors gate tests discover |
| 12-01 21:16 | `fdd54002` | Accept the upstream device fix in the fastsafetensors TP=2 post-patch gate |
| 12-01 21:12 | `13034461` | Refresh the status board: a 2026-12-02T021202Z census |
| 12-01 21:07 | `488fe55b` | Drop the dead python 3.12-slim hold the sweep now reports as stale |
| 12-01 21:05 | `9a8e1034` | Declare the three internal ghcr images as accepted sweep holds |
| 12-01 21:02 | `c29c46d0` | Read a window lock with no window-end= as open-ended, not unparseable |
| 12-01 21:00 | `259b08ed` | Refresh the status board: a 2026-12-02T020000Z census |
| 12-01 20:51 | `efc669c3` | Land the three gated images with their pins, boot verdicts and register rows |
| 12-01 20:48 | `b984d4bc` | Refresh the status board: a 2026-12-02T014802Z census |
| 12-01 20:36 | `a3f51721` | Refresh the status board: a 2026-12-02T013600Z census |
| 12-01 20:24 | `53f7b2ba` | Refresh the status board: a 2026-12-02T012401Z census |
| 12-01 20:12 | `b81c0db9` | Refresh the status board: a 2026-12-02T011201Z census |
| 12-01 20:00 | `e296987b` | Refresh the status board: a 2026-12-02T010000Z census |
| 12-01 19:48 | `033ec615` | Refresh the status board: a 2026-12-02T004800Z census |
| 12-01 19:36 | `8345b722` | Refresh the status board: a 2026-12-02T003600Z census |
| 12-01 19:24 | `5cfef15e` | Refresh the status board: a 2026-12-02T002400Z census |
| 12-01 19:12 | `ca946788` | Refresh the status board: a 2026-12-02T001201Z census |
| 12-01 19:01 | `b0aaaec5` | Refresh the status board: a 2026-12-02T000135Z census |
| 12-01 19:00 | `4b4ec26b` | Refresh the status board: a 2026-12-02T000000Z census |
| 12-01 18:48 | `517b9e6d` | Refresh the status board: a 2026-12-01T234802Z census |
| 12-01 18:36 | `8e9f21ff` | Refresh the status board: a 2026-12-01T233600Z census |
| 12-01 18:27 | `379b2537` | Record the partial pin/CVE boot sweep and the dev-cu13 mod gate |
| 12-01 18:24 | `61589442` | Refresh the status board: a 2026-12-01T232401Z census |
| 12-01 18:18 | `cf90ccbc` | Fix the stated suite total the partial commit doubled |
| 12-01 18:17 | `f5acff1e` | Accept the upstream device fix when the fastsafetensors anchor is gone |
| 12-01 18:12 | `d95b9a65` | Refresh the status board: a 2026-12-01T231201Z census |
| 12-01 18:00 | `655fd48c` | Refresh the status board: a 2026-12-01T230000Z census |
| 12-01 17:48 | `c726f612` | Refresh the status board: a 2026-12-01T224802Z census |
| 12-01 17:36 | `ab7fb0de` | Refresh the status board: a 2026-12-01T223600Z census |
| 12-01 17:24 | `ca6819e4` | Refresh the status board: a 2026-12-01T222400Z census |
| 12-01 17:12 | `83712c0b` | Refresh the status board: a 2026-12-01T221201Z census |
| 12-01 17:05 | `a9e96109` | Refresh the status board: a 2026-12-01T220532Z census |
| 12-01 17:05 | `8d39a91c` | Stage five model bodies and boot four arms; ling dies on torchcodec |
| 12-01 17:01 | `4c954783` | Refresh the status board: a 2026-12-01T220057Z census |
| 12-01 17:00 | `609b56a5` | Refresh the status board: a 2026-12-01T220000Z census |
| 12-01 16:48 | `1aae725f` | Refresh the status board: a 2026-12-01T214802Z census |
| 12-01 16:36 | `1ba58483` | Refresh the status board: a 2026-12-01T213602Z census |
| 12-01 16:35 | `78824d87` | Record the seven model-arm boots: two build-gated, five dead on absent bodies |
| 12-01 16:31 | `77dfd4cd` | Refresh the status board: a 2026-12-01T213130Z census |
| 12-01 16:24 | `cce65a7b` | Refresh the status board: a 2026-12-01T212401Z census |
| 12-01 16:15 | `15a30c82` | Boot-prove the phase B/C pin moves and record nine per-arm receipts |
| 12-01 15:36 | `a27305fc` | Record the aneda and picom rebuilds in the audit and the queue |
| 12-01 15:36 | `6ed33f4d` | Refresh the status board: a 2026-12-01T203600Z census |
| 12-01 15:11 | `47c5dfc1` | Pin picom on the CUDA 13.5 rebuild |
| 12-01 15:07 | `1e24b83b` | Pin aneda 2.1.3 on the CUDA 13.5 rebuild |
| 12-01 15:02 | `dddb9722` | Rebuild aneda and picom on CUDA 13.5 with tokio 1.53.3 |
| 12-01 15:01 | `1a8ebe04` | Refresh the status board: a 2026-12-01T200117Z census |
| 12-01 15:00 | `8ed19202` | Refresh the status board: a 2026-12-01T200000Z census |
| 12-01 14:56 | `b9a57c1d` | Drop the superseded queue lines the retarget commit doubled |
| 12-01 14:55 | `8f2603be` | Retarget the FP4-KV adapter's block-verify builder to the tree's symbol |
| 12-01 14:39 | `23d97650` | Measure the FP-4 KV acceptance: rows priced, long-prompt decode crashes |
| 12-01 14:36 | `eb59ef6b` | Refresh the status board: a 2026-12-01T193600Z census |
| 12-01 14:21 | `3278aa04` | Mark the Kolibri arm uninstrumented until its plugin flags are read |
| 12-01 14:12 | `b282e9ee` | Restate the tracked recipe count at 126 after the census arms |
| 12-01 14:12 | `a4e72ab2` | Author seven model-census arms across explore, embed and inkling |
| 12-01 13:56 | `08ba5665` | Use documentation addresses in the claim tool's fixtures and restate the suite total |
| 12-01 13:55 | `9cc35bb6` | Release sparkrun claims whose owning process has exited |
| 12-01 13:12 | `2dfa2f0b` | Refresh the status board: a 2026-12-01T181201Z census |
| 12-01 13:10 | `79d943c5` | Clear the stale done->queued hold on ds4-fp4-kv-layout-sm121-port |
| 12-01 04:48 | `3845adf9` | Refresh the status board: a 2026-12-01T094801Z census |
| 12-01 04:46 | `78c3a7da` | Close the stats row, fence the quartet, record the audit notes |
| 12-01 04:38 | `9c0da598` | Move the 13 upstream vLLM pins to v0.33.0 and record the phase C boot |
| 12-01 04:36 | `9ea8bd8d` | Refresh the status board: a 2026-12-01T093602Z census |
| 12-01 04:24 | `71e0bb67` | Refresh the status board: a 2026-12-01T092400Z census |
| 12-01 04:12 | `fa283f5f` | Refresh the status board: a 2026-12-01T091200Z census |
| 12-01 04:11 | `f6896d6c` | Move the sglang pins to v1.0.0 and the 20261201 dev digest |
| 12-01 04:01 | `6bba2c66` | Refresh the status board: a 2026-12-01T090102Z census |
| 12-01 04:00 | `0799b59d` | Refresh the status board: a 2026-12-01T090000Z census |
| 12-01 03:48 | `53239ef1` | Refresh the status board: a 2026-12-01T084801Z census |
| 12-01 03:46 | `f4885ca7` | Correct the census intro: only the seven armable checkpoints carry queue rows |
| 12-01 03:36 | `ab956dc2` | Refresh the status board: a 2026-12-01T083601Z census |
| 12-01 03:24 | `e5eb61a8` | Refresh the status board: a 2026-12-01T082401Z census |
| 12-01 03:12 | `35fa3454` | Refresh the status board: a 2026-12-01T081202Z census |
| 12-01 03:09 | `41fc259f` | Record the FP4-KV engine fix and unblock the KV-layout arm |
| 12-01 03:02 | `08fe27ea` | Refresh the status board: a 2026-12-01T080213Z census |
| 12-01 03:01 | `aa529cb8` | Skip the FlashInfer autotune and cap the decode capture at 10 rows |
| 12-01 03:00 | `d570f328` | Refresh the status board: a 2026-12-01T080000Z census |
| 12-01 02:56 | `0a9914cd` | Pin/CVE phase A: re-pin python and kokoro, correct the llama.cpp 404 |
| 12-01 02:48 | `fdf08050` | Refresh the status board: a 2026-12-01T074801Z census |
| 12-01 02:46 | `66cc1e9e` | Run the FP4-KV recipe with the c3 adapter exclusions |
| 12-01 02:43 | `04821631` | Add a dated model checkpoint census and queue seven follow-up arms |
| 12-01 02:36 | `e46ad6a5` | Refresh the status board: a 2026-12-01T073602Z census |
| 12-01 02:32 | `8122263e` | Record the 2.1.2 boot receipt |
| 12-01 02:27 | `7e83b655` | aneda 2.1.2: pin the in-flight gauge build |
| 12-01 02:24 | `d790a48b` | Refresh the status board: a 2026-12-01T072400Z census |
| 12-01 02:17 | `22391093` | Record the fired Picom upstream census in its queue row |
| 12-01 02:14 | `543c6f53` | Bump aneda to 2.1.2 with the in-flight gauge test |
| 12-01 02:00 | `2cf0e035` | Refresh the status board: a 2026-12-01T070038Z census |
| 12-01 02:00 | `d7bab2cd` | Census the fleet as red@, the user the nodes answer for |
| 12-01 01:59 | `0b07af50` | Refresh the status board: a 2026-12-01T065428Z census |
