# Board
_Generated 2026-12-01 02:24 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T07:24:00Z`–`2026-12-01T07:24:02Z` (each node's own `date -u`) on the base census `2026-12-01T07:00:39Z`, **0 h 23 min 21 s** after it: **4 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; no node probed a serve |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `1ce7f8a0…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`1ce7f8a012d60346fe79012c4990b816b7228c4feb88c2f22bce9b342a0cde91`** read locally: **263 tasks: 252 done, 3 queued, 8 blocked, 0 running — 11 open**; the head clone reads **`1ce7f8a0…`**, identical |
| window | **manual lock held** | `.local/fleet-window.lock` is present on the head: **209 B**, mtime **`2026-12-01 02:12:03.241147320 -0500`** local |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** |
| lease | **0 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (2,335 B, sha **`46d60f55…`**, mtime **`2026-12-01 02:11:56.367107274 -0500`** local) holds no fence and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T07:24:00Z`–`2026-12-01T07:24:02Z`) written to `2026-12-01T072400Z.json` and composed on the base census `2026-12-01T07:00:39Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`1ce7f8a0…`**, and the landed rows from `git log --since=2026-12-01T07:00:39Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T07:24:00Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,292,862,464 B avail** (-5,615,616, fell) · **2,915,737,956,352 B used** (+5,615,616, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **447,831 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **122,394,200 kB** (+242,640), `Cached` **28,712,292 kB** (+588,456), `AnonPages` **693,052 kB** (-8,488)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **0** in-window `exec`, oldest `2026-11-30T19:17:55.579344162-05:00 container exec_start: ba`, newest `2026-12-01T01:51:49.506501007-05:00 container exec_die 042d2` |
| .31 | **nothing live (no reservation)** — idle | `2026-12-01T07:24:01Z` (`spark-d325`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,090,400,694,272 B avail** (-10,610,606,080, fell) · **2,736,630,124,544 B used** (+10,610,606,080, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **112,831 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,177,456 kB** (+107,480,764), `Cached` **11,828,636 kB** (+9,654,192), `AnonPages` **165,120 kB** (-2,156,900)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **57** in-window `exec`, oldest `2026-12-01T01:30:05.697730974-05:00 container exec_create: t`, newest `2026-12-01T02:16:48.996876392-05:00 container destroy 089665` |
| .32 | **nothing live (no reservation)** — idle | `2026-12-01T07:24:01Z` (`spark-ec1d`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,124,021,653,504 B avail** (-9,887,744, fell) · **2,703,009,050,624 B used** (+9,887,744, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **112,891 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **123,405,496 kB** (+107,434,628), `Cached` **954,992 kB** (-795,124), `AnonPages` **154,892 kB** (-1,933,856)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **56** in-window `exec`, oldest `2026-12-01T01:28:06.004007374-05:00 container exec_die 907a5`, newest `2026-12-01T02:09:48.678374195-05:00 container destroy 907a5e` |
| .33 | **nothing live (no reservation)** — idle | `2026-12-01T07:24:01Z` (`spark-3578`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **1,102,929,379,328 B avail** (-1,499,136, fell) · **2,724,101,324,800 B used** (+1,499,136, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **112,892 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **123,405,652 kB** (+107,781,544), `Cached` **952,784 kB** (-794,944), `AnonPages` **155,428 kB** (-2,251,456)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **56** in-window `exec`, oldest `2026-12-01T01:28:06.364589330-05:00 container exec_die 165d5`, newest `2026-12-01T02:09:48.702822910-05:00 container destroy 165d5c` |
| .34 | **nothing live (no reservation)** — idle | `2026-12-01T07:24:02Z` (`spark-324e`): `docker ps -aq` **0**, running **0**, volumes **0**, `:8000` listeners **0**<br>root **902,136,344,576 B avail** (-1,540,096, fell) · **2,924,894,474,240 B used** (+1,540,096, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **112,894 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **123,379,356 kB** (+107,975,508), `Cached` **956,856 kB** (-794,600), `AnonPages` **155,332 kB** (-2,466,380)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **56** in-window `exec`, oldest `2026-12-01T01:28:06.734054219-05:00 container exec_die 06c60`, newest `2026-12-01T02:09:48.748860722-05:00 container destroy 06c60b` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T07:24:02Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **874,770,350,080 B avail** (-6,517,555,200, fell) · **2,952,260,468,736 B used** (+6,517,555,200, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **447,850 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,201,084 kB** (+60,958,432), `Cached` **25,857,140 kB** (+6,112,140), `AnonPages` **143,576 kB** (-579,972)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **79** in-window `exec`, oldest `2026-11-30T22:10:13.721527638-05:00 network connect 32288732`, newest `2026-12-01T02:21:04.137446029-05:00 image push ghcr.io/littl` |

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
Window: commits since `2026-12-01T07:00:39Z` — the base census stamp, later than the 24 h start `2026-11-30T07:24:00Z`; older rows are not shown.

| time ET | commit | one clause |
|---|---|---|
| 12-01 02:00 | `2cf0e035` | Refresh the status board: a 2026-12-01T070038Z census |
| 12-01 02:14 | `543c6f53` | Bump aneda to 2.1.2 with the in-flight gauge test |
| 12-01 02:17 | `22391093` | Record the fired Picom upstream census in its queue row |
