# Board
_Generated 2026-12-03 14:32 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-03T19:32:36Z`–`2026-12-03T19:32:39Z` (each node's own `date -u`) on the base census `2026-12-03T19:31:36Z`, **0 h 1 min 0 s** after it: **6 containers, 0 volumes** fleet-wide; **research rank** on `.31`; the fenced hosts hold running containers on `.30`, `.35`, excluded from research accounting; `/v1/models` **200**, `/health` **200** on `.31` |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `39fd6846…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`39fd68460445abd72186b48b577f27cd8640ed28b755ce3687c5e3f5d89f56e9`** read locally: **286 tasks: 261 done, 1 queued, 7 blocked, 1 running, 8 backlogged, 8 parking — 25 open**; the head clone reads **`39fd6846…`**, identical; 1 live job(s), 0 unrepresented |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-03T19:32:40Z`) |
| campaign | `sparkrun-campaign` — active, 2 runnable, no lease | head user unit `sparkrun-campaign` reads **`active`** / **`running`** (`MainPID` **1,228,618**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** and fence(s) `operator:siv@slopfarm`; its last cycle (`2026-12-03T19:32:25Z`) read the queue **ok**; **2 runnable** (7 blocked, 1 queued, 1 running) |
| lease | **1 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (3,316 B, sha **`e9f57562…`**, mtime **`2026-12-03 12:26:23.359794248 -0500`** local) holds fence **`operator:siv@slopfarm`** on `.30`, `.35` (`fenced_at` `2026-12-03T06:56:45Z`, another project's autoresearch agent, serve `None` / image `None`) and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-03T19:32:36Z`–`2026-12-03T19:32:39Z`) written to `2026-12-03T193236Z.json` and composed on the base census `2026-12-03T19:31:36Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`39fd6846…`**, and the landed rows from `git log` over the 24 h before this census |
| .30 | **fenced serve** — excluded from the research census | `2026-12-03T19:32:36Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **746,278,301,696 B avail** (-110,592, fell) · **3,080,752,517,120 B used** (+110,592, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **664,347 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,379,172 kB** (+431,308), `Cached` **20,063,436 kB** (+560), `AnonPages` **716,024 kB** (-1,896)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-03T13:03:14.621323064-05:00 container exec_create: b`, newest `2026-12-03T14:30:41.713007216-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-03T19:32:37Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **1**, `/v1/models` **200**, `/health` **200**<br>root **829,814,816,768 B avail** (-61,440, fell) · **2,997,216,002,048 B used** (+61,440, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **329,347 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **19,034,928 kB** (-4,660), `Cached` **3,079,148 kB** (+56), `AnonPages` **5,915,248 kB** (+1,876)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-03T12:26:42.601799326-05:00 container exec_start: mk`, newest `2026-12-03T13:24:14.092606720-05:00 container exec_die e8c3c` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-03T19:32:37Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **908,831,440,896 B avail** (-53,248, fell) · **2,918,199,263,232 B used** (+53,248, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **329,407 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,244,684 kB** (-11,928), `Cached` **3,271,188 kB** (+100), `AnonPages` **206,772 kB** (-1,504)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-03T12:13:28.976235197-05:00 container exec_create: c`, newest `2026-12-03T12:32:48.785679584-05:00 container destroy cd9ec3` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-03T19:32:38Z` (`spark-3578`): `docker ps -aq` **1**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **802,026,622,976 B avail** (-57,344, fell) · **3,025,004,081,152 B used** (+57,344, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **329,409 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,259,680 kB** (+6,208), `Cached` **3,257,740 kB** (+80), `AnonPages` **197,956 kB** (+672)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-03T12:15:32.348633834-05:00 container exec_create: s`, newest `2026-12-03T12:36:09.636728639-05:00 container destroy a1a25e` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-03T19:32:38Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **647,717,367,808 B avail** (-53,248, fell) · **3,179,313,451,008 B used** (+53,248, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **329,410 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,210,064 kB** (+1,980), `Cached` **3,324,416 kB** (+120), `AnonPages` **207,592 kB** (-912)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-12-03T12:34:39.955379497-05:00 container exec_create: s`, newest `2026-12-03T13:16:37.735476305-05:00 container destroy e56f75` |
| .35 | **fenced serve** — excluded from the research census | `2026-12-03T19:32:39Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **776,592,986,112 B avail** (-57,344, fell) · **3,050,437,832,704 B used** (+57,344, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **664,367 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,603,488 kB** (+166,524), `Cached` **61,526,616 kB** (+48), `AnonPages` **163,600 kB** (-107,608)<br>ring **253** events all-types (-1), **0** in-window lifecycle and **6** in-window `exec`, oldest `2026-12-03T10:45:51.897308226-05:00 container exec_die 804e6`, newest `2026-12-03T14:32:04.932731760-05:00 container exec_start: ba` |

**⚠ fleet: 3 idle of 6 · 1 queued**

**⚠ supply: 1 bootable row · 3 hosts**

## Work Queue
```mermaid
flowchart LR
  %% 7 blocked, 8 backlogged, 0 researching, 0 authoring, 7 blocker edge(s), 10 drained by fleet campaign (queue mode) (1), owner (8), sparkrun-campaign:h2h-20261107 (1), 8 rows not drawn (--all)
  r1["fleet campaign (queue mode) · drains 1"]
  r2["owner · drains 8"]
  r3["sparkrun-campaign:h2h-20261107 · drains 1"]
  t1["ask-campaign-mt-hy-mt3-30b-a3b · parking"]
  t2["ask-kolibri-sm121-port · parking"]
  t3["ask-ling-nextn-path · parking"]
  t4["ask-pin-cve-b-sglang-authoring · parking"]
  t5["ask-pin-cve-c-vllm-authoring · parking"]
  t6["b12x-engine-bump-pillow · running"]
  t7["bailing-nextn-draft-init · blocked"]
  t8["embed-mistral-multimodal-embed-1b · parking"]
  t9["explore-kolibri-1.1-fp8 · blocked"]
  t10["kolibri-sm121-sparse-kernels · blocked"]
  t11["ling-3.2-air-tp4 · blocked"]
  t12["ling-lingsante-3.1-flash-mxfp4 · blocked"]
  t13["lingsante-humming-graph-capture · queued"]
  t14["mt-hy-mt3-30b-a3b · parking"]
  t15["pin-cve-b-sglang · blocked"]
  t16["pin-cve-c-vllm · blocked"]
  t17["pin-cve-d-rebuilds · parking"]
  t2 --> t10
  t3 --> t7
  t4 --> t15
  t5 --> t16
  t7 --> t11
  t10 --> t9
  t13 --> t12
  r1 -.-> t13
  r2 -.-> t1
  r2 -.-> t2
  r2 -.-> t3
  r2 -.-> t4
  r2 -.-> t5
  r2 -.-> t8
  r2 -.-> t14
  r2 -.-> t17
  r3 -.-> t6
  classDef no-recorded-edge stroke-dasharray: 4 3
```

| job | node cost | blockers | holds | status | summary |
|---|---|---|---|---|---|
| `bailing-nextn-draft-init` — Ling-3.2-air: NEXTN draft init calls get_embed_and_head missing on the VL class | — | ask-ling-nextn-path | ling-3.2-air-tp4 | `blocked` · blocker | Blocked on `ask-ling-nextn-path`: no VL->NextN path in the pinned tree (the draft loads a second full VL model); vendor patch vs text-only is the owner's call. |
| `kolibri-sm121-sparse-kernels` — Kolibri-1.1: vendor sparse-attention kernels reject sm_121 (GB10) | — | ask-kolibri-sm121-port | explore-kolibri-1.1-fp8 | `blocked` · blocker | Blocked on `ask-kolibri-sm121-port`: the wheel hard-refuses sm_121 (vllm_model.py:255-265); vendor port vs upstream wait is the owner's call. |
| `lingsante-humming-graph-capture` — LingSante-3.1: Humming decode CUDA graph capture fails shape check (32 != 448) | quartet | — | ling-lingsante-3.1-flash-mxfp4 | `queued` · rank | — Target (72.22 GB/rank, 668 s) and NEXTN modules load; decode graph capture raises check_tensor_common tensor.h:55 as.size(0) != expected_shape[0] => 32 != 448 at max_running_requests 32. Options: vendor fix, --cuda-graph-max-bs-decode 16, o… (full note: queue.json) — evidence: `.local/authoring/lingsante-humming-graph-capture/receipt.json` |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | bailing-nextn-draft-init | — | `blocked` · blocker | Blocked on bailing-nextn-draft-init: NEXTN-off boots weights (306 s) and a 3.92M-token KV, then dies in warmup on text_config.image_patch_token missing at bailing_mrope.py:219; next is a config override or text-only serving. |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | kolibri-sm121-sparse-kernels | — | `blocked` · blocker | Blocked on kolibri-sm121-sparse-kernels: static read ends in the same hard ValueError (model/vllm_model.py:255, called at init :294), with no dense fallback and no flag — config forces FLASH_ATTN v4 — so the build waits on upstream. |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | lingsante-humming-graph-capture | — | `blocked` · blocker | Blocked on lingsante-humming-graph-capture: both cheap escapes measured dead — a 16-row capture ceiling is a no-op and graphs-off reaches READY but the first request dies in eager on the same Humming check (32!=48). |
| `b12x-engine-bump-pillow` — Bump the b12x engine: the cf5a2a53 base carries Pillow 12.3.0 (Oct-15) and needs a deliberate vLLM/engine bump with its own A/B | single | — | — | `running` · receipt | — The nine b12x single-node arms are back on the live cf5a2a53 digest after the ed000ba6 move was reverted; that pin still carries Pillow 12.3.0 from the 2026-10-15 base. Do not move the pins silently again: build/probe the bumped image, then… (full note: queue.json) — evidence: `.local/authoring/b12x-engine-bump-pillow/receipt.json` |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | ask-pin-cve-c-vllm-authoring | — | `blocked` · blocker | — Boot-prove 2026-12-01/02: the part-1 receipts stand (sensenova PASS, kimi broken on transformers 5.20.2). The part-2 window closed before the 9 media script arms and the TP=2 probe could run - renders, smoke scripts (audio8 POST /v1/audio/s… (full note: queue.json) — evidence: `head:~/benchmarks/pin-cve-c-vllm-20261201/ (probe); head:~/benchmarks/pin-cve-boot-20261201/ (per-arm boot-prove); head:~/benchmarks/media-boot-20261202/ (media tail + TP=2 receipts); head:~/benchmarks/ornith-fork-20261202/ (397B eugr read-only half); head:~/benchmarks/eugr-boot-20261202/ (eugr-nightly six boot-prove); head:~/benchmarks/b12x-boot-20261202/ (b12x single-node); head:~/benchmarks/b12x-boot-20261202/zz-qwen38-next-vllm-tp2-pinned/ (zz pair)` |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | ask-pin-cve-b-sglang-authoring | — | `blocked` · blocker | — Boot-prove 2026-12-01/02 (part 2, partial window): 8 v1.0.0 lanes booted by recipe file path on `.31`-`.34` - 7 PASS with `sglang: 1.0.0` observed and a chat answer (9b-dflash, sage-35b, yarn-1m, ornith-122b plain/nospec/dflash2, devsecllm-… (full note: queue.json) — evidence: `~/benchmarks/pin-cve-b-sglang-20261201/ (probe); head:~/benchmarks/pin-cve-boot-20261201/ (per-arm boot-prove); head:~/benchmarks/pi-lora-20261202/zz-qwen3.8-27b-pi-adapted-lora-sglang/ (boot PASS, LoRA request 200); head:~/benchmarks/minimax-rewrite-20261202/ (argv-parse, static-flags, render-dryrun, launch.log, watchdog.log, request.txt, video.json)` |
| `ask-campaign-mt-hy-mt3-30b-a3b` — Ask: human intervention for hy-mt3-30b-a3b-mt-q4km-llamacpp (converted to parking) | — | — | — | `parking` · human | — DECISION FOR THE OWNER: hy-mt3-30b-a3b-mt-q4km-llamacpp could not be measured (rc=8; no marker and no machine-readable artefact; recipe recipes/explore/hy-mt3-30b-a3b-mt-q4km-llamacpp.yaml). The campaign's mechanical attempts are exhausted.… (full note: queue.json) |
| `ask-kolibri-sm121-port` — Owner: port aleph-alpha-inference to sm_121 ourselves, or hold Kolibri-1.1 for upstream? | — | — | kolibri-sm121-sparse-kernels | `parking` · human | — PARKED FOR THE OWNER 2026-12-03: examine Kolibri-1.1 later in the owner queue; the sm_121 vendor port is not being vendored now (thread t150 closed). — evidence: `aleph_alpha_inference/model/vllm_model.py:255-265; kernels/arch.py:16; serving_compressed.py:158-181` |
| `ask-ling-nextn-path` — Owner: fund a vendor VL->NextN draft path for Ling-3.2-air, or serve it without NEXTN? | — | — | bailing-nextn-draft-init | `parking` · human | — PARKED FOR THE OWNER 2026-12-03: examine the Ling-3.2-air VL->NextN draft path later (vendor patch vs text-only); bailing-nextn-draft-init stays blocked on this row (thread t151 closed). — evidence: `.31:~/benchmarks/gated-builds-20261202/ling-3.2-air/; 8a4781b08803d449_1c15b6c4bc53 (NEXTN-off, image_patch_token)` |
| `ask-pin-cve-b-sglang-authoring` — Authoring failed: pin-cve-b-sglang | — | — | pin-cve-b-sglang | `parking` · human | — DECISION FOR THE OWNER: pin-cve-b-sglang failed authoring with 'no recipe was produced (the row names none and none is new)'. The mechanical ladder is exhausted. Decide the path: provide or vendor what the recipe needs, reshape the row, or … (full note: queue.json) |
| `ask-pin-cve-c-vllm-authoring` — Authoring failed: pin-cve-c-vllm | — | — | pin-cve-c-vllm | `parking` · human | — DECISION FOR THE OWNER: pin-cve-c-vllm failed authoring with 'no recipe was produced (the row names none and none is new)'. The mechanical ladder is exhausted. Decide the path: provide or vendor what the recipe needs, reshape the row, or cl… (full note: queue.json) |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | `parking` · human | — Census mad-science/MODEL-CENSUS-20261201.md §2. 1.24B-param dual encoder (ViT 409M + spatio-temporal 50M + text 783M), 1,024-dim, 2,500,481,719 B, apache-2.0. model_type mistral_contrastive with custom modeling code; vLLM and SGLang carry n… (full note: queue.json) — evidence: `.local/authoring/embed-mistral-multimodal-embed-1b/receipt.json` |
| `mechanics-md-anchor-resweep` — Re-derive the remaining MECHANICS.md anchors against the installed sparkrun build | — | — | — | `backlogged` · own | — Evidence: recipes/MECHANICS.md still carries ~56 package-tree anchors numbered against sparkrun 0.4.3-alpha+gd34eb23, while the host now installs 0.4.2 (uv tool /home/siv/.local/share/uv/tools/sparkrun, core/launcher.py 2865 lines). Only th… (full note: queue.json) |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | `parking` · human | — Census mad-science/MODEL-CENSUS-20261201.md §4. 30,064,725,888 params, 48 layers, 128 experts top-8, configured 262,144 context (the card recommends max_context 8192 per call), 60,144,285,893 B BF16, apache-2.0. Both engines carry the archi… (full note: queue.json) — evidence: `.local/authoring/mt-hy-mt3-30b-a3b/receipt.json` |
| `picom-census-checkpoint-retention` — Picom: audit the 13 checkpoint-retention patches against our launcher before adopting any | — | — | — | `backlogged` · own | Deferred: a ~2 h read-only audit of the 13 retention patches (#21-#34) against the aneda launcher; no build, no boot, no recipe needed. |
| `picom-census-dsml-loopguard` — Picom: apply-check the DSML/LoopGuard patches, then boot the malformed-DSML fixture after #7 | quartet | — | — | `backlogged` · own | Deferred: #2 does not apply on the pin or the image tree, so rebase it first, then one build + one boot with the malformed-DSML fixture (#35). |
| `picom-census-end-early` — Picom: re-read DSGB10_END_EARLY at the next tag, then one boot with the knob on | quartet | — | — | `backlogged` · own | Deferred: re-read DSGB10_END_EARLY at the next tag, then one boot with the knob on, a C16 cell and the greedy set. |
| `picom-census-image-prefix` — Picom: measure engine image-prefix reuse before building the #9/#41 patch | quartet | — | — | `backlogged` · own | Deferred: one pin boot (two image+text turns, one-pixel change, prefix hit from event=stats) decides whether the pin already reuses image prefixes; if confirmed, a rebased #52 build+boot is the follow-up. No quartet window now. |
| `picom-census-interleave` — Picom: decide whether interleaving prefill with decode helps a running decode | quartet | — | — | `backlogged` · own | Deferred: one build + one boot (5 runs) decides whether a 131,072-token cold prefill during a C1 decode helps the running decode; #38 applies clean on the image tree. |
| `picom-census-memory-growth` — Picom: measure per-rank memory growth under repeats against v2's 4 GiB cache cap | quartet | — | — | `backlogged` · own | Deferred: one boot — 1M-token prompt then repeats, MemAvailable per rank every 5 s against v2 4 GiB n-gram cap; no quartet window now. |
| `picom-upstream-census` — Picom upstream census: re-read tags, PRs and issues and refresh the disposition table | — | — | — | `backlogged` · own | Standing monitor (event-triggered), armed at the 2026-12-03 snapshot: tag v2.0 (22a39ac2), main 922dddb1, PR #52 newest; fires on a new tag or any PR/issue state or head change. |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | `parking` · human | — Part 1 landed 2026-12-01 (2 of the nine builds). aneda 2.1.3: fork 9c474a0 (tokio 1.53.3) built on the CUDA 13.5.0 bases, manifest 815fdc15, fingerprint 9ee54829; booted by recipe file path on the quartet READY 42 s, model.slots 16 slots/4 … (full note: queue.json) — evidence: `.local/authoring/pin-cve-d-rebuilds/receipt.json` |

## Completed Work
Window: commits since `2026-12-02T19:32:36Z` — the 24 h before this census, newest first.

| time ET | commit | one clause |
|---|---|---|
| 12-03 14:31 | `7e1d7ba0` | Refresh the status board: a 2026-12-03T193135Z census |
| 12-03 14:30 | `6569f2f2` | Refresh the status board: a 2026-12-03T193034Z census |
| 12-03 14:29 | `06b43082` | Refresh the status board: a 2026-12-03T192934Z census |
| 12-03 14:28 | `e58f027c` | Refresh the status board: a 2026-12-03T192833Z census |
| 12-03 14:27 | `8b3c8443` | Refresh the status board: a 2026-12-03T192732Z census |
| 12-03 14:26 | `a3588ecc` | Refresh the status board: a 2026-12-03T192632Z census |
| 12-03 14:26 | `75cf266c` | Mark parking owner-only: agents must get approval before parking a row |
| 12-03 14:25 | `dfcbc3bb` | Fix the register design's state count: ten states, not nine |
| 12-03 14:25 | `f8df2cea` | Refresh the status board: a 2026-12-03T192531Z census |
| 12-03 14:24 | `2f31a5cc` | Refresh the status board: a 2026-12-03T192431Z census |
| 12-03 14:23 | `6f283308` | Refresh the status board: a 2026-12-03T192330Z census |
| 12-03 14:22 | `a549422c` | Refresh the status board: a 2026-12-03T192229Z census |
| 12-03 14:21 | `137db54c` | Refresh the status board: a 2026-12-03T192129Z census |
| 12-03 14:20 | `c317ecef` | Refresh the status board: a 2026-12-03T192029Z census |
| 12-03 14:19 | `936ccf9b` | Refresh the status board: a 2026-12-03T191928Z census |
| 12-03 14:18 | `cb749c2a` | Refresh the status board: a 2026-12-03T191828Z census |
| 12-03 14:17 | `2e704163` | Refresh the status board: a 2026-12-03T191727Z census |
| 12-03 14:16 | `3f1919f6` | Refresh the status board: a 2026-12-03T191626Z census |
| 12-03 14:15 | `eaba6ec7` | Refresh the status board: a 2026-12-03T191525Z census |
| 12-03 14:14 | `5da27985` | Refresh the status board: a 2026-12-03T191425Z census |
| 12-03 14:13 | `47471055` | Refresh the status board: a 2026-12-03T191324Z census |
| 12-03 14:12 | `8cb896ed` | Refresh the status board: a 2026-12-03T191223Z census |
| 12-03 14:11 | `662616fa` | Refresh the status board: a 2026-12-03T191123Z census |
| 12-03 14:10 | `dee21fb7` | Refresh the status board: a 2026-12-03T191022Z census |
| 12-03 14:09 | `4fe2fae2` | Refresh the status board: a 2026-12-03T190922Z census |
| 12-03 14:08 | `fca8cc61` | Refresh the status board: a 2026-12-03T190821Z census |
| 12-03 14:07 | `9e97906e` | Refresh the status board: a 2026-12-03T190720Z census |
| 12-03 14:06 | `10bf09ef` | Refresh the status board: a 2026-12-03T190619Z census |
| 12-03 14:05 | `c0bed3cf` | Refresh the status board: a 2026-12-03T190519Z census |
| 12-03 14:04 | `3ce97138` | Refresh the status board: a 2026-12-03T190418Z census |
| 12-03 14:03 | `01a05a88` | Refresh the status board: a 2026-12-03T190318Z census |
| 12-03 14:02 | `46cbfb6e` | Refresh the status board: a 2026-12-03T190217Z census |
| 12-03 14:01 | `dc269c66` | Refresh the status board: a 2026-12-03T190117Z census |
| 12-03 14:00 | `38fb16ca` | Refresh the status board: a 2026-12-03T190016Z census |
| 12-03 13:59 | `daa5232a` | Refresh the status board: a 2026-12-03T185916Z census |
| 12-03 13:58 | `9738fa06` | Refresh the status board: a 2026-12-03T185815Z census |
| 12-03 13:57 | `e6ec2295` | Refresh the status board: a 2026-12-03T185714Z census |
| 12-03 13:56 | `2fb86cf6` | Refresh the status board: a 2026-12-03T185613Z census |
| 12-03 13:55 | `309c17c9` | Refresh the status board: a 2026-12-03T185513Z census |
| 12-03 13:54 | `b564972c` | Refresh the status board: a 2026-12-03T185412Z census |
| 12-03 13:53 | `cfe2312f` | Refresh the status board: a 2026-12-03T185312Z census |
| 12-03 13:52 | `a9045519` | Refresh the status board: a 2026-12-03T185211Z census |
| 12-03 13:51 | `e15c911e` | Refresh the status board: a 2026-12-03T185111Z census |
| 12-03 13:50 | `33a2a634` | Refresh the status board: a 2026-12-03T185010Z census |
| 12-03 13:49 | `2b42dfbd` | Refresh the status board: a 2026-12-03T184910Z census |
| 12-03 13:48 | `3f626d69` | Refresh the status board: a 2026-12-03T184809Z census |
| 12-03 13:47 | `88474d7b` | Refresh the status board: a 2026-12-03T184709Z census |
| 12-03 13:46 | `1c88ee99` | Refresh the status board: a 2026-12-03T184608Z census |
| 12-03 13:45 | `4b9499ac` | Refresh the status board: a 2026-12-03T184508Z census |
| 12-03 13:44 | `f24411fe` | Refresh the status board: a 2026-12-03T184408Z census |
| 12-03 13:43 | `38afe471` | Refresh the status board: a 2026-12-03T184307Z census |
| 12-03 13:42 | `72200882` | Refresh the status board: a 2026-12-03T184207Z census |
| 12-03 13:41 | `860b815d` | Refresh the status board: a 2026-12-03T184105Z census |
| 12-03 13:40 | `d025a18c` | Refresh the status board: a 2026-12-03T184004Z census |
| 12-03 13:39 | `75507080` | Refresh the status board: a 2026-12-03T183904Z census |
| 12-03 13:38 | `acc35169` | Refresh the status board: a 2026-12-03T183803Z census |
| 12-03 13:37 | `2a18da68` | Refresh the status board: a 2026-12-03T183703Z census |
| 12-03 13:36 | `369e54fe` | Refresh the status board: a 2026-12-03T183603Z census |
| 12-03 13:35 | `2ed40821` | Refresh the status board: a 2026-12-03T183502Z census |
| 12-03 13:34 | `628fa552` | Refresh the status board: a 2026-12-03T183400Z census |
| 12-03 13:33 | `b0dc75d1` | Refresh the status board: a 2026-12-03T183300Z census |
| 12-03 13:32 | `a6168ffd` | Refresh the status board: a 2026-12-03T183159Z census |
| 12-03 13:31 | `54c1c74c` | Refresh the status board: a 2026-12-03T183058Z census |
| 12-03 13:30 | `2043b548` | Refresh the status board: a 2026-12-03T182957Z census |
| 12-03 13:29 | `423c17ce` | Refresh the status board: a 2026-12-03T182857Z census |
| 12-03 13:28 | `0ec2e2e8` | Refresh the status board: a 2026-12-03T182756Z census |
| 12-03 13:27 | `7d82f158` | Refresh the status board: a 2026-12-03T182656Z census |
| 12-03 13:25 | `09ee2c22` | Refresh the status board: a 2026-12-03T182555Z census |
| 12-03 13:25 | `65f8b9dd` | Refresh the stated suite total for the health-mirror test |
| 12-03 13:25 | `e9ccdeb8` | Publisher: mirror the head's health record to the local state root |
| 12-03 13:24 | `ad3e47b4` | Refresh the status board: a 2026-12-03T182415Z census |
| 12-03 13:24 | `51133655` | Board tick: watch and read the health record at the campaign state root |
| 12-03 13:24 | `ad33dbb8` | Refresh the status board: a 2026-12-03T182356Z census |
| 12-03 13:18 | `20837195` | Register: apply 1 outbox op |
| 12-03 13:12 | `54b86083` | Register: apply 1 outbox op |
| 12-03 13:10 | `ab1a893a` | Supply watcher: only running containers hold a host |
| 12-03 13:09 | `c1a78e9f` | Campaign state: move the carrier out of the Syncthing-synced tree |
| 12-03 13:08 | `efba977b` | Refresh the status board: a 2026-12-03T180849Z census |
| 12-03 13:08 | `d67abaee` | Refresh the status board: a 2026-12-03T180819Z census |
| 12-03 13:07 | `8b9f33de` | Refresh the status board: a 2026-12-03T180749Z census |
| 12-03 13:07 | `f3d5edcb` | Refresh the status board: a 2026-12-03T180719Z census |
| 12-03 13:06 | `072575a6` | Refresh the status board: a 2026-12-03T180649Z census |
| 12-03 13:06 | `32e3cd8e` | Refresh the status board: a 2026-12-03T180618Z census |
| 12-03 13:05 | `1ae0d8c9` | Refresh the status board: a 2026-12-03T180549Z census |
| 12-03 13:05 | `983e2f54` | Refresh the status board: a 2026-12-03T180519Z census |
| 12-03 13:04 | `dd1d2f1f` | Refresh the status board: a 2026-12-03T180449Z census |
| 12-03 13:04 | `c78ab2ac` | Refresh the status board: a 2026-12-03T180419Z census |
| 12-03 13:03 | `d31719b8` | Refresh the status board: a 2026-12-03T180348Z census |
| 12-03 13:03 | `9b88ec67` | Refresh the status board: a 2026-12-03T180319Z census |
| 12-03 13:02 | `d270bea8` | Refresh the status board: a 2026-12-03T180248Z census |
| 12-03 13:02 | `85e5c383` | Refresh the status board: a 2026-12-03T180218Z census |
| 12-03 13:01 | `0b0af7f2` | Refresh the status board: a 2026-12-03T180149Z census |
| 12-03 13:01 | `88d48bd9` | Refresh the status board: a 2026-12-03T180118Z census |
| 12-03 13:00 | `d1f6c00a` | Refresh the status board: a 2026-12-03T180048Z census |
| 12-03 13:00 | `3439b79f` | Register writer guard: the publisher is a reader, not a second writer |
| 12-03 13:00 | `0e79c33d` | Refresh the status board: a 2026-12-03T180019Z census |
| 12-03 12:59 | `6944b672` | Refresh the status board: a 2026-12-03T175946Z census |
| 12-03 12:54 | `0a8f15ce` | Refresh the status board: a 2026-12-03T175448Z census |
| 12-03 12:54 | `8e5a3aae` | Refresh the status board: a 2026-12-03T175418Z census |
| 12-03 12:53 | `da6a7655` | Refresh the status board: a 2026-12-03T175348Z census |
| 12-03 12:53 | `da0504be` | Refresh the status board: a 2026-12-03T175318Z census |
| 12-03 12:53 | `741afdac` | Refresh the Picom census at PR #52 and unblock its seven deferrals |
| 12-03 12:52 | `b31a29a8` | Refresh the status board: a 2026-12-03T175248Z census |
| 12-03 12:52 | `01d41ace` | Refresh the status board: a 2026-12-03T175206Z census |
| 12-03 12:51 | `e09feed4` | Refresh the status board: a 2026-12-03T175147Z census |
| 12-03 12:51 | `14b0c7b2` | Refresh the status board: a 2026-12-03T175143Z census |
| 12-03 12:51 | `88b0df4e` | Refresh the status board: a 2026-12-03T175138Z census |
| 12-03 12:51 | `6ef4e4d9` | Refresh the status board: a 2026-12-03T175127Z census |
| 12-03 12:51 | `809b2a44` | Refresh the status board: a 2026-12-03T175122Z census |
| 12-03 12:51 | `17300dc1` | Refresh the status board: a 2026-12-03T175113Z census |
| 12-03 12:51 | `24f1b5e8` | Refresh the status board: a 2026-12-03T175109Z census |
| 12-03 12:51 | `a5b5a9c1` | Refresh the status board: a 2026-12-03T175100Z census |
| 12-03 12:50 | `64650759` | Refresh the status board: a 2026-12-03T175053Z census |
| 12-03 12:50 | `235f9ae8` | Refresh the status board: a 2026-12-03T175047Z census |
| 12-03 12:50 | `129e5d38` | Refresh the status board: a 2026-12-03T175017Z census |
| 12-03 12:49 | `34e7b51f` | Refresh the status board: a 2026-12-03T174947Z census |
| 12-03 12:49 | `32961b8a` | Refresh the status board: a 2026-12-03T174916Z census |
| 12-03 12:48 | `f975af63` | Refresh the status board: a 2026-12-03T174846Z census |
| 12-03 12:48 | `6bdde255` | Refresh the status board: a 2026-12-03T174817Z census |
| 12-03 12:47 | `d2f8e153` | Refresh the status board: a 2026-12-03T174747Z census |
| 12-03 12:47 | `dea2ea35` | Refresh the status board: a 2026-12-03T174716Z census |
| 12-03 12:46 | `c94b65d9` | Refresh the status board: a 2026-12-03T174647Z census |
| 12-03 12:46 | `e1760618` | Refresh the status board: a 2026-12-03T174616Z census |
| 12-03 12:45 | `83fee982` | Refresh the status board: a 2026-12-03T174547Z census |
| 12-03 12:45 | `c600d352` | Refresh the status board: a 2026-12-03T174517Z census |
| 12-03 12:44 | `cf9ba39a` | Refresh the status board: a 2026-12-03T174446Z census |
| 12-03 12:44 | `0d409b2c` | Refresh the status board: a 2026-12-03T174416Z census |
| 12-03 12:43 | `63124ea4` | Refresh the status board: a 2026-12-03T174347Z census |
| 12-03 12:43 | `4d41446d` | Refresh the status board: a 2026-12-03T174317Z census |
| 12-03 12:42 | `70f5bdea` | Refresh the status board: a 2026-12-03T174247Z census |
| 12-03 12:42 | `a4d5a0e3` | Refresh the status board: a 2026-12-03T174217Z census |
| 12-03 12:41 | `57178dd9` | Refresh the status board: a 2026-12-03T174146Z census |
| 12-03 12:41 | `6cceb029` | Refresh the status board: a 2026-12-03T174117Z census |
| 12-03 12:40 | `2ab67465` | Refresh the status board: a 2026-12-03T174047Z census |
| 12-03 12:40 | `76e9334f` | Register publisher: apply ops to origin's register, never the worktree |
| 12-03 12:40 | `1acec232` | Refresh the status board: a 2026-12-03T174016Z census |
| 12-03 12:39 | `9fb956cc` | Refresh the status board: a 2026-12-03T173946Z census |
| 12-03 12:39 | `0646a613` | Refresh the status board: a 2026-12-03T173923Z census |
| 12-03 12:38 | `c5fe182b` | Refresh the status board: a 2026-12-03T173855Z census |
| 12-03 12:38 | `5b8e55ea` | Refresh the status board: a 2026-12-03T173822Z census |
| 12-03 12:38 | `3a16e3c0` | Refresh the status board: a 2026-12-03T173757Z census |
| 12-03 12:37 | `9ce42748` | Refresh the status board: a 2026-12-03T173726Z census |
| 12-03 12:36 | `699c2150` | Refresh the status board: a 2026-12-03T173656Z census |
| 12-03 12:36 | `91f85b39` | Refresh the status board: a 2026-12-03T173637Z census |
| 12-03 12:36 | `59345ea0` | Register: apply 1 outbox op |
| 12-03 12:36 | `cd5c5a10` | Refresh the status board: a 2026-12-03T173625Z census |
| 12-03 12:35 | `b705c57f` | Refresh the status board: a 2026-12-03T173550Z census |
| 12-03 12:35 | `df92862f` | Refresh the status board: a 2026-12-03T173525Z census |
| 12-03 12:34 | `580bc9c6` | Refresh the status board: a 2026-12-03T173455Z census |
| 12-03 12:34 | `74da07d9` | Refresh the status board: a 2026-12-03T173436Z census |
| 12-03 12:34 | `0a718306` | Register: apply 1 outbox op |
| 12-03 12:34 | `8c2f65d8` | Refresh the status board: a 2026-12-03T173424Z census |
| 12-03 12:33 | `8d07a1b8` | Refresh the status board: a 2026-12-03T173355Z census |
| 12-03 12:33 | `9b99970f` | Refresh the status board: a 2026-12-03T173335Z census |
| 12-03 12:33 | `fbad703e` | Register: apply 4 outbox ops |
| 12-03 12:33 | `7160326d` | Refresh the status board: a 2026-12-03T173325Z census |
| 12-03 12:32 | `9a2f0287` | Register: apply 14 outbox ops |
| 12-03 12:32 | `15e2f0fd` | Refresh the status board: a 2026-12-03T173239Z census |
| 12-03 12:32 | `d09865a7` | Refresh the status board: a 2026-12-03T173235Z census |
| 12-03 12:32 | `0ea3e1b8` | Refresh the status board: a 2026-12-03T173219Z census |
| 12-03 12:31 | `ed337464` | Refresh the status board: a 2026-12-03T173154Z census |
| 12-03 12:31 | `80a5032c` | Refresh the status board: a 2026-12-03T173118Z census |
| 12-03 12:30 | `9c6ea679` | Refresh the status board: a 2026-12-03T173048Z census |
| 12-03 12:30 | `17550b64` | Refresh the status board: a 2026-12-03T173018Z census |
| 12-03 12:29 | `bc818659` | Refresh the status board: a 2026-12-03T172952Z census |
| 12-03 12:29 | `2ca33b1b` | Refresh the status board: a 2026-12-03T172917Z census |
| 12-03 12:28 | `cb98fd7b` | Refresh the status board: a 2026-12-03T172851Z census |
| 12-03 12:28 | `a61c3d6e` | Refresh the status board: a 2026-12-03T172821Z census |
| 12-03 12:28 | `a8111cc6` | Refresh the status board: a 2026-12-03T172802Z census |
| 12-03 12:27 | `5b123fa2` | Refresh the status board: a 2026-12-03T172731Z census |
| 12-03 12:27 | `10725e2d` | Refresh the status board: a 2026-12-03T172705Z census |
| 12-03 12:26 | `793eadf1` | Refresh the status board: a 2026-12-03T172635Z census |
| 12-03 12:26 | `0ee4eedd` | Refresh the status board: a 2026-12-03T172615Z census |
| 12-03 12:26 | `643cf37f` | Refresh the status board: a 2026-12-03T172605Z census |
| 12-03 12:25 | `cf1874fe` | Refresh the status board: a 2026-12-03T172555Z census |
| 12-03 12:25 | `bef0b8f4` | Refresh the status board: a 2026-12-03T172535Z census |
| 12-03 12:25 | `1ccc7b44` | Refresh the status board: a 2026-12-03T172516Z census |
| 12-03 12:25 | `9cecf75b` | Refresh the status board: a 2026-12-03T172505Z census |
| 12-03 12:24 | `7f6a157b` | Refresh the status board: a 2026-12-03T172455Z census |
| 12-03 12:24 | `6e9a1219` | Refresh the status board: a 2026-12-03T172435Z census |
| 12-03 12:24 | `c5f74f85` | Refresh the status board: a 2026-12-03T172416Z census |
| 12-03 12:23 | `c88ecc90` | Refresh the status board: a 2026-12-03T172355Z census |
| 12-03 12:23 | `e341338d` | Refresh the status board: a 2026-12-03T172335Z census |
| 12-03 12:23 | `64ed664d` | Refresh the status board: a 2026-12-03T172325Z census |
| 12-03 12:23 | `bd2cf58a` | Refresh the status board: a 2026-12-03T172315Z census |
| 12-03 12:23 | `80a21fa3` | Refresh the status board: a 2026-12-03T172305Z census |
| 12-03 12:22 | `6fdf4b9b` | Refresh the status board: a 2026-12-03T172255Z census |
| 12-03 12:22 | `2d286fcb` | Register outbox: finish the test migration and drop the address default |
| 12-03 12:22 | `911b7e8c` | Refresh the status board: a 2026-12-03T172228Z census |
| 12-03 12:21 | `1891e65b` | Campaign: submit register transitions through an outbox |
| 12-03 12:17 | `002698af` | Refresh the status board: a 2026-12-03T171734Z census |
| 12-03 12:17 | `34fb7613` | Refresh the status board: a 2026-12-03T171727Z census |
| 12-03 12:00 | `c367f492` | Refresh the status board: a 2026-12-03T170047Z census |
| 12-03 12:11 | `954a1a1e` | Campaign: embed-mistral-multimodal-embed-1b running |
| 12-03 12:11 | `aeeb4f57` | Campaign: lingsante-humming-graph-capture queued |
| 12-03 12:00 | `891c58d8` | Refresh the status board: a 2026-12-03T170026Z census |
| 12-03 11:59 | `12b02c20` | Record the fleet facts and the no-git-on-the-head rule |
| 12-03 11:56 | `9209cec9` | Refresh the status board: a 2026-12-03T165636Z census |
| 12-03 11:57 | `0b068d28` | Campaign: lingsante-humming-graph-capture |
| 12-03 11:56 | `7a09cb16` | Campaign: lingsante-humming-graph-capture running |
| 12-03 11:55 | `50b27c61` | Refresh the status board: a 2026-12-03T165545Z census |
| 12-03 11:55 | `0e4e3571` | Replay the head's register transitions when the publisher is diverged |
| 12-03 11:55 | `5a6922b5` | Campaign: replay head transitions onto origin (0 skipped) |
| 12-03 11:51 | `0d8ba3d4` | Refresh the stated suite total so the board can push |
| 12-03 11:51 | `3e646dca` | Refresh the status board: a 2026-12-03T165101Z census |
| 12-03 11:45 | `b5fd1843` | Refresh the status board: a 2026-12-03T164510Z census |
| 12-03 11:49 | `d4153652` | Campaign: lingsante-humming-graph-capture running |
| 12-03 11:45 | `489116d1` | Queue pin-cve-d-rebuilds: recipes/explore/zz-llamacpp-cuda135-engine-bump.yaml validated by the authoring runner |
| 12-03 11:44 | `36d77232` | Refresh the status board: a 2026-12-03T164419Z census |
| 12-03 11:44 | `50b61ed8` | Skip a cycle on a read error, pull the head, and skip an untracked recipe |
| 12-03 11:41 | `4ce49311` | Refresh the status board: a 2026-12-03T164140Z census |
| 12-03 11:43 | `494fddc4` | Campaign: embed-mistral-multimodal-embed-1b running |
| 12-03 11:41 | `65524e58` | Settle the orphaned inkling serve |
| 12-03 11:41 | `40455123` | Refresh the status board: a 2026-12-03T164132Z census |
| 12-03 11:39 | `dfb55454` | Ship four worker slots as the campaign default |
| 12-03 11:37 | `83f9ce2d` | Refresh the status board: a 2026-12-03T163715Z census |
| 12-03 11:40 | `12a9c1f6` | Campaign: embed-skill-venus-0.6b |
| 12-03 11:39 | `de93a47c` | Campaign: embed-mistral-multimodal-embed-1b |
| 12-03 11:38 | `8ceb0f4c` | Campaign: embed-skill-venus-0.6b running |
| 12-03 11:37 | `3e6dc03f` | Campaign: embed-mistral-multimodal-embed-1b running |
| 12-03 11:36 | `780f10ad` | Stop the cycle on a register read error, and widen the publish wait |
| 12-03 11:31 | `5023cefb` | Campaign: embed-mistral-multimodal-embed-1b |
| 12-03 11:29 | `d45dbca4` | Honor an explicit --max-parallel on a reopened campaign |
| 12-03 11:28 | `89c224b9` | Refresh the status board: a 2026-12-03T162853Z census |
| 12-03 11:26 | `a816f930` | Park the bogus CVE artifact and re-arm the row |
| 12-03 11:26 | `63dc6888` | Require an authored recipe to answer its row |
| 12-03 11:26 | `7207e7bf` | Refresh the status board: a 2026-12-03T162614Z census |
| 12-03 11:26 | `ddaad1ef` | Refresh the status board: a 2026-12-03T162608Z census |
| 12-03 11:10 | `c0c8a824` | Refresh the status board: a 2026-12-03T161036Z census |
| 12-03 11:26 | `ed1564e2` | Campaign: embed-mistral-multimodal-embed-1b running |
| 12-03 11:24 | `18f82978` | Campaign: embed-mistral-multimodal-embed-1b queued |
| 12-03 11:22 | `4e12c1e6` | Campaign: embed-mistral-multimodal-embed-1b |
| 12-03 11:20 | `8d1b8cdb` | Campaign: embed-mistral-multimodal-embed-1b running |
| 12-03 11:18 | `65381765` | Campaign: mt-hy-mt3-30b-a3b parking |
| 12-03 11:17 | `2b6083fd` | Campaign: mt-hy-mt3-30b-a3b running |
| 12-03 11:14 | `b5615a90` | Campaign: mt-hy-mt3-30b-a3b running |
| 12-03 11:10 | `8b2f807a` | Queue pin-cve-d-rebuilds: recipes/explore/zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp.yaml validated by the authoring runner |
| 12-03 11:08 | `bd34e596` | Read the head's SSH URL from an untracked env file |
| 12-03 11:06 | `6ce65aeb` | Refresh the status board: a 2026-12-03T160556Z census |
| 12-03 11:05 | `0489d773` | Record the live inkling container's job id |
| 12-03 11:05 | `7b875cca` | Publish the head's register commits from the workstation |
| 12-03 10:57 | `2113e11d` | Run the ask scan against the committed archive, and refresh the stated total |
| 12-03 10:56 | `f1b60f91` | Park the campaign's machine ask and publish it |
| 12-03 10:56 | `d72b7c50` | Scan every open ask for its thread when no id list is given |
| 12-03 10:55 | `f3a3e795` | Refresh the status board: a 2026-12-03T155517Z census |
| 12-03 10:54 | `d296efa3` | Park the machine asks and seed the pin retry ladder |
| 12-03 10:54 | `bd05b699` | Retry a failed authoring turn before parking it, and publish every campaign write |
| 12-03 10:53 | `8fd32b3d` | Refresh the stated suite total so the board can push |
| 12-03 10:53 | `af38fef8` | Refresh the status board: a 2026-12-03T155306Z census |
| 12-03 03:43 | `c4091db1` | Refresh the status board: a 2026-12-03T084352Z census |
| 12-03 03:43 | `ce56a47c` | Queue b12x-engine-bump-pillow: recipes/qwen4/zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml validated by the authoring runner |
| 12-03 03:40 | `62497b93` | Refresh the status board: a 2026-12-03T084055Z census |
| 12-03 03:30 | `84cfb768` | Refresh the status board: a 2026-12-03T083035Z census |
| 12-03 03:30 | `c9d1d626` | Queue embed-skill-venus-0.6b: recipes/embed/skill-venus-embedding-0.6b-vllm.yaml validated by the authoring runner |
| 12-03 03:25 | `f9cf1f6b` | Refresh the status board: a 2026-12-03T082555Z census |
| 12-03 03:25 | `f1d54021` | Queue embed-mistral-multimodal-embed-1b: recipes/embed/mistral-multimodal-embed-1b-transformers.yaml validated by the authoring runner |
| 12-03 03:15 | `28949cb9` | Refresh the status board: a 2026-12-03T081536Z census |
| 12-03 03:13 | `9b042fa4` | Refresh the stated suite total so the board can push |
| 12-03 03:13 | `ba563037` | Park the two owner questions and retry the pin authoring turn |
| 12-03 03:12 | `e18fa5de` | Add a parking lot for jobs that need human work |
| 12-03 03:11 | `3c2386f1` | Refresh the status board: a 2026-12-03T081123Z census |
| 12-03 03:11 | `c42af94c` | Refresh the status board: a 2026-12-03T081114Z census |
| 12-03 03:11 | `2e199e30` | Refresh the status board: a 2026-12-03T081102Z census |
| 12-03 03:10 | `64028e43` | Refresh the status board: a 2026-12-03T081050Z census |
| 12-03 03:10 | `2c2326cf` | Refresh the status board: a 2026-12-03T081025Z census |
| 12-03 03:10 | `c5826996` | Queue lingsante-humming-graph-capture: recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang-nospec.yaml validated by the authoring runner |
| 12-03 03:05 | `0674f93c` | Refresh the status board: a 2026-12-03T080551Z census |
| 12-03 03:05 | `6fbf9a3b` | Back off a repeatedly failing arm and park it after three identical failures |
| 12-03 03:05 | `7784cf62` | Refresh the status board: a 2026-12-03T080530Z census |
| 12-03 03:01 | `88e96c1c` | Refresh the stated suite total so the board can push |
| 12-03 03:00 | `16facd10` | Refresh the status board: a 2026-12-03T080017Z census |
| 12-03 03:00 | `c8320767` | Let one defective register row skip instead of wedging the queue read |
| 12-03 02:52 | `e2554ca4` | Refresh the status board: a 2026-12-03T075217Z census |
| 12-03 02:51 | `337e22b8` | Refresh the status board: a 2026-12-03T075147Z census |
| 12-03 02:51 | `8674bcc0` | Refresh the status board: a 2026-12-03T075117Z census |
| 12-03 02:50 | `f483291b` | Refresh the status board: a 2026-12-03T075048Z census |
| 12-03 02:50 | `2839c2db` | Refresh the status board: a 2026-12-03T075041Z census |
| 12-03 02:50 | `31232f5f` | Refresh the status board: a 2026-12-03T075034Z census |
| 12-03 02:50 | `dc066bd4` | Queue mt-hy-mt3-30b-a3b: recipes/explore/hy-mt3-30b-a3b-mt-q4km-llamacpp.yaml validated by the authoring runner |
| 12-03 02:50 | `cd5104a7` | Refresh the status board: a 2026-12-03T075017Z census |
| 12-03 02:50 | `62521bf7` | Read the scheduler's register from origin/main, not the flapping worktree |
| 12-03 02:49 | `b58ccd40` | Refresh the status board: a 2026-12-03T074947Z census |
| 12-03 02:49 | `7db63e98` | Refresh the status board: a 2026-12-03T074917Z census |
| 12-03 02:48 | `de640884` | Refresh the status board: a 2026-12-03T074846Z census |
| 12-03 02:48 | `ce55bbd7` | Refresh the status board: a 2026-12-03T074817Z census |
| 12-03 02:47 | `c74a1905` | Refresh the status board: a 2026-12-03T074746Z census |
| 12-03 02:47 | `68f13fcf` | Refresh the status board: a 2026-12-03T074716Z census |
| 12-03 02:46 | `6ebd6ed6` | Refresh the status board: a 2026-12-03T074645Z census |
| 12-03 02:46 | `6eb30b3b` | Refresh the status board: a 2026-12-03T074625Z census |
| 12-03 02:46 | `cc9bc474` | Refresh the status board: a 2026-12-03T074615Z census |
| 12-03 02:45 | `e6b86fb8` | Refresh the status board: a 2026-12-03T074545Z census |
| 12-03 02:45 | `9b83c56d` | Refresh the status board: a 2026-12-03T074539Z census |
| 12-03 02:45 | `53a24079` | Refresh the status board: a 2026-12-03T074515Z census |
| 12-03 02:45 | `a0eef0ce` | Queue inkling-2-mini-pi-lora: recipes/inkling/inkling-2-mini-pi-adapted-lora.yaml validated by the authoring runner |
| 12-03 02:44 | `82f0ca95` | Refresh the status board: a 2026-12-03T074445Z census |
| 12-03 02:44 | `e51d5c32` | Refresh the status board: a 2026-12-03T074415Z census |
| 12-03 02:43 | `674a26cf` | Refresh the status board: a 2026-12-03T074344Z census |
| 12-03 02:43 | `5ce647e8` | Refresh the status board: a 2026-12-03T074315Z census |
| 12-03 02:42 | `5fc36ef9` | Park embed-skill-venus until the head index is rebuilt |
| 12-03 02:42 | `a5ae69be` | Refresh the status board: a 2026-12-03T074252Z census |
| 12-03 02:42 | `b611203b` | Refresh the status board: a 2026-12-03T074244Z census |
| 12-03 02:42 | `65343826` | Refresh the status board: a 2026-12-03T074240Z census |
| 12-03 02:42 | `94a853d2` | Refresh the status board: a 2026-12-03T074213Z census |
| 12-03 02:42 | `12527f36` | Queue embed-skill-venus-0.6b: recipes/embed/skill-venus-embedding-0.6b-vllm.yaml validated by the authoring runner |
| 12-03 02:41 | `77d314ca` | Park the five unreadable-recipe rows until the head index is rebuilt |
| 12-03 02:41 | `d85439a5` | Refresh the status board: a 2026-12-03T074147Z census |
| 12-03 02:41 | `53a728d4` | Refresh the status board: a 2026-12-03T074109Z census |
| 12-03 02:40 | `e9f3b55c` | Refresh the status board: a 2026-12-03T074008Z census |
| 12-03 02:39 | `c75d29de` | Refresh the status board: a 2026-12-03T073945Z census |
| 12-03 02:39 | `a7b8486f` | Queue embed-mistral-multimodal-embed-1b: recipes/embed/mistral-multimodal-embed-1b-transformers.yaml validated by the authoring runner |
| 12-03 02:38 | `bb22bee1` | Refresh the status board: a 2026-12-03T073817Z census |
| 12-03 02:37 | `212b3c6f` | Refresh the status board: a 2026-12-03T073747Z census |
| 12-03 02:37 | `efc5ebae` | Refresh the status board: a 2026-12-03T073717Z census |
| 12-03 02:36 | `ba10c72c` | Refresh the status board: a 2026-12-03T073647Z census |
| 12-03 02:36 | `600ce5f6` | Refresh the status board: a 2026-12-03T073619Z census |
| 12-03 02:35 | `0f82e50b` | Refresh the status board: a 2026-12-03T073547Z census |
| 12-03 02:35 | `25220f15` | Refresh the status board: a 2026-12-03T073517Z census |
| 12-03 02:34 | `74032139` | Refresh the status board: a 2026-12-03T073447Z census |
| 12-03 02:34 | `0070b4bb` | Refresh the status board: a 2026-12-03T073417Z census |
| 12-03 02:33 | `f7881f21` | Refresh the status board: a 2026-12-03T073347Z census |
| 12-03 02:33 | `34c29b35` | Refresh the status board: a 2026-12-03T073317Z census |
| 12-03 02:32 | `081c00eb` | Refresh the status board: a 2026-12-03T073248Z census |
| 12-03 02:32 | `1b454224` | Refresh the status board: a 2026-12-03T073226Z census |
| 12-03 02:32 | `adea49ab` | Refresh the status board: a 2026-12-03T073217Z census |
| 12-03 02:31 | `92fb8b01` | Refresh the status board: a 2026-12-03T073147Z census |
| 12-03 02:31 | `1b1f93f2` | Bootstrap the board's input ledger so a health change is never skipped |
| 12-03 02:31 | `6ab5844b` | Refresh the status board: a 2026-12-03T073117Z census |
| 12-03 02:30 | `bbce360e` | Refresh the status board: a 2026-12-03T073048Z census |
| 12-03 02:30 | `987beb0d` | Refresh the status board: a 2026-12-03T073017Z census |
| 12-03 02:28 | `2d1d3fdc` | Refresh the stated suite total so the board can push |
| 12-03 02:28 | `28d79d35` | Make the supervisor's health visible and the board local-first |
| 12-03 02:09 | `701d3e06` | Publish the register audit failure (7 violation(s)) |
| 12-03 01:42 | `d7d6e742` | Register the remaining MECHANICS.md anchor re-derivation as backlogged work |
| 12-03 01:42 | `3805c739` | Refresh the status board: a 2026-12-03T064215Z census |
| 12-03 01:41 | `54440553` | Re-derive the post_exec and post_commands anchors against the installed 0.4.2 build |
| 12-03 01:35 | `6577867b` | Re-derive the stop_after_post anchor against the installed 0.4.2 build |
| 12-03 01:13 | `49b906e6` | Describe the states without restating the transition list |
| 12-03 01:04 | `52797ef9` | Refresh the status board: a 2026-12-03T060416Z census |
| 12-03 01:02 | `3ead55cf` | Make the board-render check worktree-free; land the staged lingsante recipe |
| 12-03 01:00 | `89d4348d` | Refresh the stated suite total so the board can push |
| 12-03 01:00 | `06c43403` | Refresh the status board: a 2026-12-03T060000Z census |
| 12-03 00:59 | `a1d050b2` | Point the docs at the schema and make the board the only derived view |
| 12-03 00:59 | `7f89ff3a` | Put the supply line on a timer: promote, author, validate, push, queue |
| 12-03 00:58 | `dc9bc7ff` | Guard the register's single writer and retire the session director |
| 12-03 00:58 | `413e8d94` | Audit the register before the board and in the push gate |
| 12-03 00:57 | `27041027` | Move every unbootable queued row to authoring; strip one stray done field |
| 12-03 00:57 | `6e244c98` | Close the register schema: one defects engine, audit, and a total repair |
