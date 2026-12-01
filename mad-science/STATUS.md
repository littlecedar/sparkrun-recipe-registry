# Board
_Generated 2026-12-01 03:00 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T08:00:00Z`–`2026-12-01T08:00:02Z` (each node's own `date -u`) on the base census `2026-12-01T07:48:02Z`, **0 h 11 min 58 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.34`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `8cee4e94…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`8cee4e94639d24af0294f469cd42bdd8c354e898983296e2498da4f68a7d06d4`** read locally: **273 tasks: 252 done, 13 queued, 8 blocked, 0 running — 21 open**; the head clone reads **`8cee4e94…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **209 B**, mtime **`2026-12-01 02:12:03.241147320 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,335 B, sha **`46d60f55…`**, mtime **`2026-12-01 02:11:56.367107274 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T08:00:00Z`–`2026-12-01T08:00:02Z`) written to `2026-12-01T080000Z.json` and composed on the base census `2026-12-01T07:48:02Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`8cee4e94…`**, and the landed rows from `git log --since=2026-12-01T07:48:02Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T08:00:00Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,284,240,384 B avail** (-1,425,408, fell) · **2,915,746,578,432 B used** (+1,425,408, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **449,991 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,306,336 kB** (+60,550,148), `Cached` **19,208,520 kB** (+19,528), `AnonPages` **903,560 kB** (-526,344)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **13** in-window `exec`, oldest `2026-11-30T21:26:27.095207059-05:00 container exec_start: ba`, newest `2026-12-01T02:51:34.415151631-05:00 container exec_die 042d2` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-01T08:00:01Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,103,556,796,416 B avail** (-9,248,768, fell) · **2,723,474,022,400 B used** (+9,248,768, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **114,991 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **25,395,672 kB** (+601,320), `Cached` **11,229,060 kB** (-5,621,316), `AnonPages` **6,682,432 kB** (+1,003,852)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **256** in-window `exec`, oldest `2026-12-01T02:53:25.573201768-05:00 container exec_start: CM`, newest `2026-12-01T03:00:00.572787213-05:00 container exec_die 89eca` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-01T08:00:01Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,136,781,635,584 B avail** (-17,473,536, fell) · **2,690,249,068,544 B used** (+17,473,536, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **115,051 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **26,685,400 kB** (+827,944), `Cached` **12,885,796 kB** (-3,520,184), `AnonPages` **5,508,560 kB** (+1,196,720)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **256** in-window `exec`, oldest `2026-12-01T02:53:25.463332342-05:00 container exec_start: CM`, newest `2026-12-01T03:00:00.945550828-05:00 container exec_die a8eaf` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-01T08:00:01Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,072,569,794,560 B avail** (-17,461,248, fell) · **2,754,460,909,568 B used** (+17,461,248, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **115,052 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **26,821,208 kB** (+2,402,076), `Cached` **12,793,276 kB** (-5,519,768), `AnonPages` **5,347,644 kB** (+988,512)<br>ring **253** events all-types (-1), **0** in-window lifecycle and **253** in-window `exec`, oldest `2026-12-01T02:53:25.342304501-05:00 container exec_start: CM`, newest `2026-12-01T02:59:57.668325109-05:00 container exec_start: CM` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-01T08:00:02Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **978,681,024,512 B avail** (-17,526,784, fell) · **2,848,349,794,304 B used** (+17,526,784, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **115,054 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **26,817,016 kB** (+3,950,936), `Cached` **18,572,136 kB** (-1,609,844), `AnonPages` **5,369,948 kB** (+880,452)<br>ring **256** events all-types (+2), **0** in-window lifecycle and **256** in-window `exec`, oldest `2026-12-01T02:53:25.308176179-05:00 container exec_start: CM`, newest `2026-12-01T03:00:01.709178690-05:00 container exec_die a4d57` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T08:00:02Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,713,464,832 B avail** (-42,823,680, fell) · **2,952,317,353,984 B used** (+42,823,680, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **450,010 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,104,520 kB** (-56,832), `Cached` **82,722,904 kB** (+55,206,148), `AnonPages` **254,104 kB** (+45,292)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-11-30T22:10:59.169368829-05:00 network disconnect 32288`, newest `2026-12-01T02:51:03.731859714-05:00 image pull littlecedar/d` |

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
| `picom-upstream-census` — Picom upstream census: re-read tags, PRs and issues and refresh the disposition table | — | — | picom-census-interleave, picom-census-checkpoint-retention, picom-census-image-prefix, picom-census-dsml-loopguard, picom-census-engram-io-wq, picom-census-memory-growth, picom-census-end-early | queued | — Trigger (an event, not a clock): a new tag on origin not named in the census header (checked: 7c123ad4..v2.0 (22a39ac2), main 922dddb1 at 2026-12-01), or any PR/issue whose state or head sha differs from that snapshot. Check 2026-12-01: FIR… (full note: queue.json) |
| `picom-census-image-prefix` — Picom: measure engine image-prefix reuse before building the #9/#41 patch | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: 1 boot on the pin (the image path is already in v2). Two identical image+text turns, then a one-pixel change; read the engine's prefix-hit figure from event=stats. Decides real and safe before any build. Famili… (full note: queue.json) |
| `picom-census-checkpoint-retention` — Picom: audit the 13 checkpoint-retention patches against our launcher before adopting any | — | picom-upstream-census | — | blocked | — Smallest deciding experiment: a one-page audit of the 13 patches (#21-#34) against recipes/ds4/mods/aneda-launcher/launch.sh — we own restarts and front.table survives, so most of the family may have no user. Cost: ~2 h read, no build, no b… (full note: queue.json) |
| `picom-census-end-early` — Picom: re-read DSGB10_END_EARLY at the next tag, then one boot with the knob on | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: no build now. Re-read at the next tag (commit 147a984, post-tag); then 1 boot with DSGB10_END_EARLY on, a C16 cell and the greedy set (census §4g). |
| `picom-census-engram-io-wq` — Picom: trial Engram io-wq (#37) once the io_uring machine change is acceptable | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: 1 boot with tools/enable-io-uring.py applied to the fleet daemons (a machine change, reverted after) plus a C1/C16 cell. Blocked on that machine change being acceptable at all. Family #37 (census §4e). |
| `picom-census-memory-growth` — Picom: measure per-rank memory growth under repeats against v2's 4 GiB cache cap | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: 1 boot — a 1M-token prompt then a run of repeats, sampling MemAvailable from each rank node's /proc/meminfo every 5 s (or the boot watchdog's per-probe mem_avail=<pct>%). Compare the plateau with v2's documente… (full note: queue.json) |
| `picom-census-dsml-loopguard` — Picom: apply-check the DSML/LoopGuard patches, then boot the malformed-DSML fixture after #7 | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: git apply --check on the pin now (0 boots); the full decision waits for #7's replacement, then 1 build + 1 boot with the malformed-DSML fixture. Families #2/#35 (DSML parse, LoopGuard; census §4d). |
| `picom-census-interleave` — Picom: decide whether interleaving prefill with decode helps a running decode | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: one 131,072-token cold prefill issued while a C1 decode runs (5 runs), compared with the pin's same cell; decides whether a paused prefill helps the decode or only the waiter. Cost: 1 build + 1 boot. Families #… (full note: queue.json) |
| `ds4-aneda-stats-inflight` — Aneda engine: emit the interval's average requests in flight (inflight=%.2f) on the stats: line | single | — | — | queued | — Owner report (sparkrun session 2026-11-26): the monitor's `jobs` metric was fed by `reqs_stock+reqs_steered`, which is the interval's SERVED total (requests that finished in the 10 s tick), not a concurrency gauge. The owner wants the avera… (full note: queue.json) |
| `ds4-fp4kv-engine-fix-non-c3` — Rebuild the FP4-KV image on a non-c3 base or adapt the recipe for the c3 tree | — | — | ds4-fp4-kv-layout-sm121-port | queued | — THREE BOOT ATTEMPTS FAILED on the same wall (serve log: serve-reaped-*.log in the boot receipt). The c3-reconciled base has incompatible kernel modules: sglang.kernels.ops.attention.dsv4.wo_a_bf16 is missing (the c3 tree renamed it to wo_a)… (full note: queue.json) |
| `embed-skill-venus-0.6b` — Skill-Venus-Embedding-0.6B: clone the lane's qwen3 pooling arm onto the skill-retrieval checkpoint | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §6. Fine-tune of Qwen/Qwen3-Embedding-0.6B, 595,776,512 params F32 (2,394,589,855 B repo), 1,024-dim, apache-2.0. Same qwen3 pooling architecture as recipes/embed/qwen3-embedding-0.6b-vllm-b12x.ya… (full note: queue.json) |
| `inkling-2-mini-pi-lora` — Inkling-2-Mini pi-adapted: serve the RL LoRA on the shipped arms and run the 7-turn tool-calling trial | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §3. PEFT LoRA (53,507,400 B, plus an identical vllm/ copy) on thinkingmachines/Inkling-2-Mini; apache-2.0; the card reports +12.7 points on Terminal-Bench 2.1 at a 1 h budget. Two routes: vLLM --e… (full note: queue.json) |
| `mt-hy-mt3-30b-a3b` — Hy-MT3-30B-A3B: first arm in a proposed mt lane, Q4_K_M GGUF on the resident llama.cpp image | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §4. 30,064,725,888 params, 48 layers, 128 experts top-8, configured 262,144 context (the card recommends max_context 8192 per call), 60,144,285,893 B BF16, apache-2.0. Both engines carry the archi… (full note: queue.json) |
| `embed-mistral-multimodal-embed-1b` — Mistral-Multimodal-Embed-1B: author a transformers script arm for the custom-code dual encoder | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §2. 1.24B-param dual encoder (ViT 409M + spatio-temporal 50M + text 783M), 1,024-dim, 2,500,481,719 B, apache-2.0. model_type mistral_contrastive with custom modeling code; vLLM and SGLang carry n… (full note: queue.json) |
| `ling-3.2-air-tp4` — Ling-3.2-air: TP4 SGLang arm on the day-0 image with NEXTN MTP, 262k context | quartet | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §7. 124B total / 5.5B active hybrid-linear MoE VL, 262,144 context, 129,299,950,046 B FP8 (120.42 GiB), MIT. The card's day-0 image lmsysorg/sglang:dev-Ling-3.0-flash-VL publishes an arm64 manifes… (full note: queue.json) |
| `explore-kolibri-1.1-fp8` — Kolibri-1.1: build an arm64 vLLM 0.33 image with aleph-alpha-inference v2 and boot the FP8 checkpoint | single | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §1. New model, not a re-pin: model_type kolibri1_1 with 4:1 sliding-window-to-sparse attention; 77,556,017,718 B FP8 weights (72.23 GiB), 75.1B total / 3.44B active, 262,144 native context, apache… (full note: queue.json) |
| `ling-lingsante-3.1-flash-mxfp4` — LingSante-3.1-flash-MXFP4: build an SGLang image with the Humming MoE runner, then boot TP4/EP4 | quartet | — | — | queued | — Census mad-science/MODEL-CENSUS-20261201.md §5. ~560B total / ~25B active (294.3B stored params, 277.8B of them I8 packing MXFP4 pairs), 72 layers, 512 experts top-8, 262,144 context, 313,231,877,012 B (291.72 GiB), MIT. SGLang main carries… (full note: queue.json) |
| `ds4-fp4-kv-layout-sm121-port` — DS4 1017 SM121: port the V41/V41_FP4 KV layout so fp4 KV is admissible — dtype is not a lever today, and sizing lies about fp4 | quartet | ds4-fp4kv-engine-fix-non-c3 | — | blocked | — FP4-KV image built and pushed. SGLang side: ghcr.io/littlecedar/aneda@sha256:b5de5272edd983e41059154f10d862a44c25f8f5f403fafd48ad0778b95ceed6 (the dsv41-sm121-dg:0.2.1-fi073e base + patch_dsv41_fp4kv.py + fp4kv_kv_format.py). Recipe at reci… (full note: queue.json) |
| `pin-cve-c-vllm` — Pin/CVE phase C: move the vLLM pins (v0.32.0 13 rows to v0.33.0; eugr-nightly 6 rows and b12x 8 rows to 20261201) and boot every moved lane | single | — | — | queued | — From mad-science/PIN-CVE-AUDIT-20261201.md A3. v0.33.0 fixes CVE-2026-130684/5/6; CVE-2026-139818 has no release fix and stays open. The ornith 0.29.1 image and the 3 glm53-flash rows carry the worst pre-0.31 set and are urgent. Digest-only… (full note: queue.json) |
| `pin-cve-b-sglang` — Pin/CVE phase B: move the 29 sglang pins (v0.5.22 16 rows to v0.5.23 or v1.0.0; dev-cu13 and its variants to 1f2a1a575a42) and boot every moved lane | single | — | — | queued | — From mad-science/PIN-CVE-AUDIT-20261201.md A2. Digest-only container edits: no builds. v0.5.22 fixes the Pillow CRITICALs but not CVE-2026-127222; v1.0.0 fixes the whole <=0.5.22 set at major-version risk. The 13 dev-* rows move to the curr… (full note: queue.json) |
| `pin-cve-d-rebuilds` — Pin/CVE phase D: the GPU rebuilds (aneda, picom, llama.cpp, dsv41 chain, tensorfold-glm53, kolibri, decision2) on CUDA 13.5 bases | single | — | — | queued | — From mad-science/PIN-CVE-AUDIT-20261201.md A5. Nine required arm64 builds (two knapcio Dockerfiles share one base; the two tensorfold builds bundle): CUDA 13.5 for aneda/picom/llama.cpp/kolibri/decision2, an sglang >=0.5.23 base for the dsv… (full note: queue.json) |

## Completed Work
Window: commits since `2026-12-01T07:48:02Z` — the base census stamp, later than the 24 h start `2026-11-30T08:00:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 02:48 | `fdf08050` | Refresh the status board: a 2026-12-01T074801Z census |
| 12-01 02:56 | `0a9914cd` | Pin/CVE phase A: re-pin python and kokoro, correct the llama.cpp 404 |
