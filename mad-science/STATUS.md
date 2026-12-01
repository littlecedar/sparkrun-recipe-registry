# Board
_Generated 2026-12-01 02:36 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T07:36:02Z`–`2026-12-01T07:36:04Z` (each node's own `date -u`) on the base census `2026-12-01T07:24:00Z`, **0 h 12 min 2 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.31`, `.32`, `.33`, `.34`, `.35`; `/v1/models` **200**, `/health` **200** on `.31` |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `1ce7f8a0…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`1ce7f8a012d60346fe79012c4990b816b7228c4feb88c2f22bce9b342a0cde91`** read locally: **263 tasks: 252 done, 3 queued, 8 blocked, 0 running — 11 open**; the head clone reads **`1ce7f8a0…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **209 B**, mtime **`2026-12-01 02:12:03.241147320 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,335 B, sha **`46d60f55…`**, mtime **`2026-12-01 02:11:56.367107274 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T07:36:02Z`–`2026-12-01T07:36:04Z`) written to `2026-12-01T073602Z.json` and composed on the base census `2026-12-01T07:24:00Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`1ce7f8a0…`**, and the landed rows from `git log --since=2026-12-01T07:24:00Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T07:36:02Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,292,923,904 B avail** (+61,440, rose) · **2,915,737,894,912 B used** (-61,440, fell)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **448,553 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,013,704 kB** (-380,496), `Cached` **30,554,244 kB** (+1,841,952), `AnonPages` **734,524 kB** (+41,472)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **32** in-window `exec`, oldest `2026-11-30T19:26:38.397214839-05:00 container exec_create: b`, newest `2026-12-01T02:36:01.313562186-05:00 container destroy 75fdbb` |
| .31 | **live containers** — 1 running, research accounting | `2026-12-01T07:36:03Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **2**, `/v1/models` **200**, `/health` **200**<br>root **1,085,388,025,856 B avail** (-5,012,668,416, fell) · **2,741,642,792,960 B used** (+5,012,668,416, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **113,553 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **16,628,772 kB** (-106,548,684), `Cached` **1,692,464 kB** (-10,136,172), `AnonPages` **1,391,140 kB** (+1,226,020)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **87** in-window `exec`, oldest `2026-12-01T01:47:05.635963496-05:00 container exec_create: t`, newest `2026-12-01T02:35:35.641382322-05:00 container exec_die f7e21` |
| .32 | **live containers** — 1 running, research accounting | `2026-12-01T07:36:03Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,119,008,645,120 B avail** (-5,013,008,384, fell) · **2,708,022,059,008 B used** (+5,013,008,384, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **113,613 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **17,010,244 kB** (-106,395,252), `Cached` **1,267,580 kB** (+312,588), `AnonPages` **1,063,072 kB** (+908,180)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **55** in-window `exec`, oldest `2026-12-01T01:40:05.970711779-05:00 container exec_create: t`, newest `2026-12-01T02:35:36.007758874-05:00 container exec_die e5c23` |
| .33 | **live containers** — 1 running, research accounting | `2026-12-01T07:36:04Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,097,916,362,752 B avail** (-5,013,016,576, fell) · **2,729,114,341,376 B used** (+5,013,016,576, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **113,614 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **17,011,212 kB** (-106,394,440), `Cached` **1,266,972 kB** (+314,188), `AnonPages` **1,059,636 kB** (+904,208)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **55** in-window `exec`, oldest `2026-12-01T01:40:06.338906032-05:00 container exec_create: t`, newest `2026-12-01T02:35:36.374461684-05:00 container exec_die 78ccf` |
| .34 | **live containers** — 1 running, research accounting | `2026-12-01T07:36:04Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **897,123,377,152 B avail** (-5,012,967,424, fell) · **2,929,907,441,664 B used** (+5,012,967,424, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **113,616 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **16,983,916 kB** (-106,395,440), `Cached` **1,269,100 kB** (+312,244), `AnonPages` **1,061,432 kB** (+906,100)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **55** in-window `exec`, oldest `2026-12-01T01:40:06.855225907-05:00 container exec_create: t`, newest `2026-12-01T02:35:36.757574495-05:00 container exec_die 0dcbb` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T07:36:04Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,769,313,792 B avail** (-1,036,288, fell) · **2,952,261,505,024 B used** (+1,036,288, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **448,572 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,181,516 kB** (-19,568), `Cached` **25,863,560 kB** (+6,420), `AnonPages` **147,720 kB** (+4,144)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-11-30T22:10:13.721527638-05:00 network connect 32288732`, newest `2026-12-01T02:21:04.137446029-05:00 image push ghcr.io/littl` |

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
| `ds4-fp4-kv-layout-sm121-port` — DS4 1017 SM121: port the V41/V41_FP4 KV layout so fp4 KV is admissible — dtype is not a lever today, and sizing lies about fp4 | quartet | ds4-fp4kv-engine-fix-non-c3 | — | blocked | — FP4-KV image built and pushed. SGLang side: ghcr.io/littlecedar/aneda@sha256:b5de5272edd983e41059154f10d862a44c25f8f5f403fafd48ad0778b95ceed6 (the dsv41-sm121-dg:0.2.1-fi073e base + patch_dsv41_fp4kv.py + fp4kv_kv_format.py). Recipe at reci… (full note: queue.json) |

## Completed Work
Window: commits since `2026-12-01T07:24:00Z` — the base census stamp, later than the 24 h start `2026-11-30T07:36:02Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 02:24 | `d790a48b` | Refresh the status board: a 2026-12-01T072400Z census |
| 12-01 02:27 | `7e83b655` | aneda 2.1.2: pin the in-flight gauge build |
| 12-01 02:32 | `8122263e` | Record the 2.1.2 boot receipt |
