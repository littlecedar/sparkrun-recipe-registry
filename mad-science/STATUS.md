# Board
_Generated 2026-12-01 02:48 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T07:48:02Z`–`2026-12-01T07:48:04Z` (each node's own `date -u`) on the base census `2026-12-01T07:36:02Z`, **0 h 12 min 0 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.34`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `7031fafb…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`7031fafbce9a742274a28882d125ce92391ee47f0d9dd2ae66d08dc9f0998f37`** read locally: **270 tasks: 252 done, 10 queued, 8 blocked, 0 running — 18 open**; the head clone reads **`7031fafb…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **209 B**, mtime **`2026-12-01 02:12:03.241147320 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,335 B, sha **`46d60f55…`**, mtime **`2026-12-01 02:11:56.367107274 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T07:48:02Z`–`2026-12-01T07:48:04Z`) written to `2026-12-01T074801Z.json` and composed on the base census `2026-12-01T07:36:02Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`7031fafb…`**, and the landed rows from `git log --since=2026-12-01T07:36:02Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T07:48:02Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,285,665,792 B avail** (-7,258,112, fell) · **2,915,745,153,024 B used** (+7,258,112, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **449,272 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **61,756,188 kB** (-60,257,516), `Cached` **19,188,992 kB** (-11,365,252), `AnonPages` **1,429,904 kB** (+695,380)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **41** in-window `exec`, oldest `2026-11-30T20:35:05.065734579-05:00 image untag sha256:6379f`, newest `2026-12-01T02:47:12.634032298-05:00 container exec_start: ba` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-01T07:48:02Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,103,566,045,184 B avail** (+18,178,019,328, rose) · **2,723,464,773,632 B used** (-18,178,019,328, fell)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **114,272 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **24,794,352 kB** (+8,165,580), `Cached` **16,850,376 kB** (+15,157,912), `AnonPages` **5,678,580 kB** (+4,287,440)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **134** in-window `exec`, oldest `2026-12-01T02:16:48.996876392-05:00 container destroy 089665`, newest `2026-12-01T02:47:58.242591415-05:00 container exec_start: CM` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-01T07:48:02Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,136,799,109,120 B avail** (+17,790,464,000, rose) · **2,690,231,595,008 B used** (-17,790,464,000, fell)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **114,332 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **25,857,456 kB** (+8,847,212), `Cached` **16,405,980 kB** (+15,138,400), `AnonPages` **4,311,840 kB** (+3,248,768)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **122** in-window `exec`, oldest `2026-12-01T02:03:06.087992548-05:00 container exec_die 907a5`, newest `2026-12-01T02:47:58.245647704-05:00 container exec_start: CM` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-01T07:48:03Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,072,587,255,808 B avail** (-25,329,106,944, fell) · **2,754,443,448,320 B used** (+25,329,106,944, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **114,334 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **24,419,132 kB** (+7,407,920), `Cached` **18,313,044 kB** (+17,046,072), `AnonPages` **4,359,132 kB** (+3,299,496)<br>ring **254** events all-types (-2), **0** in-window lifecycle and **122** in-window `exec`, oldest `2026-12-01T02:03:36.301069902-05:00 container exec_start: ta`, newest `2026-12-01T02:47:58.270255796-05:00 container exec_start: CM` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-01T07:48:03Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **978,698,551,296 B avail** (+81,575,174,144, rose) · **2,848,332,267,520 B used** (-81,575,174,144, fell)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **114,335 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **22,866,080 kB** (+5,882,164), `Cached` **20,181,980 kB** (+18,912,880), `AnonPages` **4,489,496 kB** (+3,428,064)<br>ring **254** events all-types (-2), **0** in-window lifecycle and **122** in-window `exec`, oldest `2026-12-01T02:03:36.683388870-05:00 container exec_start: ta`, newest `2026-12-01T02:47:58.253037843-05:00 container exec_start: CM` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T07:48:04Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,756,288,512 B avail** (-13,025,280, fell) · **2,952,274,530,304 B used** (+13,025,280, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **449,291 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,161,352 kB** (-20,164), `Cached` **27,516,756 kB** (+1,653,196), `AnonPages` **208,812 kB** (+61,092)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **33** in-window `exec`, oldest `2026-11-30T22:10:59.047018305-05:00 container start 92503f86`, newest `2026-12-01T02:45:52.350635974-05:00 container exec_die 804e6` |

## Work Queue
```mermaid
flowchart LR
  %% 8 blocked, 8 blocker edge(s), 10 drained by session director (10)
  r1["session director · owns 10"]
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

## Completed Work
Window: commits since `2026-12-01T07:36:02Z` — the base census stamp, later than the 24 h start `2026-11-30T07:48:01Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 02:36 | `e46ad6a5` | Refresh the status board: a 2026-12-01T073602Z census |
| 12-01 02:43 | `04821631` | Add a dated model checkpoint census and queue seven follow-up arms |
| 12-01 02:46 | `66cc1e9e` | Run the FP4-KV recipe with the c3 adapter exclusions |
