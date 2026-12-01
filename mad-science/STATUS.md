# Board
_Generated 2026-12-01 02:00 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T07:00:39Z`–`2026-12-01T07:00:41Z` (each node's own `date -u`) on the base census `2026-12-01T06:54:28Z`, **0 h 6 min 11 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; the fenced hosts hold running containers on `.31`, `.32`, `.33`, `.34`, excluded from research accounting; `/v1/models` **200**, `/health` **200** on `.31` |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `897b537b…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`897b537ba942a39b6562f583f45be04032267dcf50f7d546e87dd6496658de14`** read locally: **263 tasks: 252 done, 3 queued, 8 blocked, 0 running — 11 open**; the head clone reads **`897b537b…`**, identical |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-01T07:00:42Z`) |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** and fence(s) `operator:sparkrun-t1-20261129` |
| lease | **1 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (1,968 B, sha **`b856078b…`**, mtime **`2026-12-01 01:54:27.074880536 -0500`** local) holds fence **`operator:sparkrun-t1-20261129`** on `.31`, `.32`, `.33`, `.34` (`fenced_at` `2026-11-30T04:06:27Z`, production serve back online 2026-11-29 (recipe deepseek-v4.1-flash-1017-aneda-tp4-1m-oea, model deepseek-ai/DeepSeek-V4.1-Flash-1017), serve `63f79054c74111b0_ff045dcbd7a4` / image `303302b13ef0`) and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T07:00:39Z`–`2026-12-01T07:00:41Z`) written to `2026-12-01T070038Z.json` and composed on the base census `2026-12-01T06:54:28Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`897b537b…`**, and the landed rows from `git log --since=2026-12-01T06:54:28Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T07:00:39Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,298,478,080 B avail** (-29,229,056, fell) · **2,915,732,340,736 B used** (+29,229,056, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **446,430 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,151,560 kB** (-200,084), `Cached` **28,123,836 kB** (+22,064), `AnonPages` **701,540 kB** (-8,268)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-11-30T19:17:55.579344162-05:00 container exec_start: ba`, newest `2026-12-01T01:51:49.506501007-05:00 container exec_die 042d2` |
| .31 | **fenced serve** — excluded from the research census | `2026-12-01T07:00:40Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **2**, `/v1/models` **200**, `/health` **200**<br>root **1,101,011,300,352 B avail** (-659,456, fell) · **2,726,019,518,464 B used** (+659,456, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **111,430 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **15,696,692 kB** (-36,428), `Cached` **2,174,444 kB** (+2,380), `AnonPages` **2,322,020 kB** (+30,376)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **39** in-window `exec`, oldest `2026-12-01T01:18:05.611748226-05:00 container exec_die 10448`, newest `2026-12-01T02:00:35.672160371-05:00 container exec_die 10448` |
| .32 | **fenced serve** — excluded from the research census | `2026-12-01T07:00:40Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,124,031,541,248 B avail** (-544,768, fell) · **2,702,999,162,880 B used** (+544,768, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **111,490 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **15,970,868 kB** (-6,480), `Cached` **1,750,116 kB** (+3,464), `AnonPages` **2,088,748 kB** (+38,452)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **39** in-window `exec`, oldest `2026-12-01T01:18:05.984290058-05:00 container exec_die 907a5`, newest `2026-12-01T02:00:36.069461996-05:00 container exec_die 907a5` |
| .33 | **fenced serve** — excluded from the research census | `2026-12-01T07:00:40Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,102,930,878,464 B avail** (-8,937,472, fell) · **2,724,099,825,664 B used** (+8,937,472, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **111,491 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **15,624,108 kB** (-25,296), `Cached` **1,747,728 kB** (+3,292), `AnonPages` **2,406,884 kB** (+52,672)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **39** in-window `exec`, oldest `2026-12-01T01:18:06.360808358-05:00 container exec_die 165d5`, newest `2026-12-01T02:00:36.487711417-05:00 container exec_die 165d5` |
| .34 | **fenced serve** — excluded from the research census | `2026-12-01T07:00:41Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **902,137,884,672 B avail** (-8,937,472, fell) · **2,924,892,934,144 B used** (+8,937,472, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **111,493 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **15,403,848 kB** (-60,808), `Cached` **1,751,456 kB** (+3,260), `AnonPages` **2,621,712 kB** (+59,116)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **39** in-window `exec`, oldest `2026-12-01T01:18:06.726737472-05:00 container exec_die 06c60`, newest `2026-12-01T02:00:36.914920668-05:00 container exec_die 06c60` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T07:00:41Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **881,287,905,280 B avail** (-4,411,392, fell) · **2,945,742,913,536 B used** (+4,411,392, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **446,449 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **62,242,652 kB** (-60,922,404), `Cached` **19,745,000 kB** (-10,456,024), `AnonPages` **723,548 kB** (+581,212)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **35** in-window `exec`, oldest `2026-11-30T22:09:17.122559885-05:00 container attach 92186ee`, newest `2026-12-01T02:00:06.842823421-05:00 container exec_start: ba` |

## Work Queue
```mermaid
flowchart LR
  %% 8 blocked, 8 blocker edge(s), 3 drained by session director (3)
  r1["session director · owns 3"]
  t1["ds4-aneda-stats-inflight · queued"]
  t2["ds4-fp4-kv-layout-sm121-port · blocked"]
  t3["ds4-fp4kv-engine-fix-non-c3 · queued"]
  t4["picom-census-checkpoint-retention · blocked"]
  t5["picom-census-dsml-loopguard · blocked"]
  t6["picom-census-end-early · blocked"]
  t7["picom-census-engram-io-wq · blocked"]
  t8["picom-census-image-prefix · blocked"]
  t9["picom-census-interleave · blocked"]
  t10["picom-census-memory-growth · blocked"]
  t11["picom-upstream-census · queued"]
  t3 --> t2
  t11 --> t4
  t11 --> t5
  t11 --> t6
  t11 --> t7
  t11 --> t8
  t11 --> t9
  t11 --> t10
  r1 -.-> t1
  r1 -.-> t3
  r1 -.-> t11
  classDef no-recorded-edge stroke-dasharray: 4 3
```

| job | node cost | blockers | holds | status | summary |
|---|---|---|---|---|---|
| `picom-upstream-census` — Picom upstream census: re-read tags, PRs and issues and refresh the disposition table | — | — | picom-census-interleave, picom-census-checkpoint-retention, picom-census-image-prefix, picom-census-dsml-loopguard, picom-census-engram-io-wq, picom-census-memory-growth, picom-census-end-early | queued | — Trigger (an event, not a clock): a new tag on origin not named in the census header (checked: 7c123ad4..v2.0 (22a39ac2)), or any PR/issue whose state or head sha differs from that snapshot. On trigger: gh release list, CHANGES.md at the new… (full note: queue.json) |
| `picom-census-image-prefix` — Picom: measure engine image-prefix reuse before building the #9/#41 patch | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: 1 boot on the pin (the image path is already in v2). Two identical image+text turns, then a one-pixel change; read the engine's prefix-hit figure from event=stats. Decides real and safe before any build. Famili… (full note: queue.json) |
| `picom-census-checkpoint-retention` — Picom: audit the 13 checkpoint-retention patches against our launcher before adopting any | — | picom-upstream-census | — | blocked | — Smallest deciding experiment: a one-page audit of the 13 patches (#21-#34) against recipes/ds4/mods/aneda-launcher/launch.sh — we own restarts and front.table survives, so most of the family may have no user. Cost: ~2 h read, no build, no b… (full note: queue.json) |
| `picom-census-end-early` — Picom: re-read DSGB10_END_EARLY at the next tag, then one boot with the knob on | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: no build now. Re-read at the next tag (commit 147a984, post-tag); then 1 boot with DSGB10_END_EARLY on, a C16 cell and the greedy set (census §4g). |
| `picom-census-engram-io-wq` — Picom: trial Engram io-wq (#37) once the io_uring machine change is acceptable | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: 1 boot with tools/enable-io-uring.py applied to the fleet daemons (a machine change, reverted after) plus a C1/C16 cell. Blocked on that machine change being acceptable at all. Family #37 (census §4e). |
| `picom-census-memory-growth` — Picom: measure per-rank memory growth under repeats against v2's 4 GiB cache cap | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: 1 boot — a 1M-token prompt then a run of repeats, sampling MemAvailable from each rank node's /proc/meminfo every 5 s (or the boot watchdog's per-probe mem_avail=<pct>%). Compare the plateau with v2's documente… (full note: queue.json) |
| `picom-census-dsml-loopguard` — Picom: apply-check the DSML/LoopGuard patches, then boot the malformed-DSML fixture after #7 | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: git apply --check on the pin now (0 boots); the full decision waits for #7's replacement, then 1 build + 1 boot with the malformed-DSML fixture. Families #2/#35 (DSML parse, LoopGuard; census §4d). |
| `picom-census-interleave` — Picom: decide whether interleaving prefill with decode helps a running decode | quartet | picom-upstream-census | — | blocked | — Smallest deciding experiment: one 131,072-token cold prefill issued while a C1 decode runs (5 runs), compared with the pin's same cell; decides whether a paused prefill helps the decode or only the waiter. Cost: 1 build + 1 boot. Families #… (full note: queue.json) |
| `ds4-aneda-stats-inflight` — Aneda engine: emit the interval's average requests in flight (inflight=%.2f) on the stats: line | single | — | — | queued | — Owner report (sparkrun session 2026-11-26): the monitor's `jobs` metric was fed by `reqs_stock+reqs_steered`, which is the interval's SERVED total (requests that finished in the 10 s tick), not a concurrency gauge. The owner wants the avera… (full note: queue.json) |
| `ds4-fp4kv-engine-fix-non-c3` — Rebuild the FP4-KV image on a non-c3 base or adapt the recipe for the c3 tree | — | — | ds4-fp4-kv-layout-sm121-port | queued | — THREE BOOT ATTEMPTS FAILED on the same wall (serve log: serve-reaped-*.log in the boot receipt). The c3-reconciled base has incompatible kernel modules: sglang.kernels.ops.attention.dsv4.wo_a_bf16 is missing (the c3 tree renamed it to wo_a)… (full note: queue.json) |
| `ds4-fp4-kv-layout-sm121-port` — DS4 1017 SM121: port the V41/V41_FP4 KV layout so fp4 KV is admissible — dtype is not a lever today, and sizing lies about fp4 | quartet | ds4-fp4kv-engine-fix-non-c3 | — | blocked | — FP4-KV image built and pushed. SGLang side: ghcr.io/littlecedar/aneda@sha256:b5de5272edd983e41059154f10d862a44c25f8f5f403fafd48ad0778b95ceed6 (the dsv41-sm121-dg:0.2.1-fi073e base + patch_dsv41_fp4kv.py + fp4kv_kv_format.py). Recipe at reci… (full note: queue.json) |

## Completed Work
Window: commits since `2026-12-01T06:54:28Z` — the base census stamp, later than the 24 h start `2026-11-30T07:00:38Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 01:59 | `0b07af50` | Refresh the status board: a 2026-12-01T065428Z census |
| 12-01 02:00 | `d7bab2cd` | Census the fleet as red@, the user the nodes answer for |
