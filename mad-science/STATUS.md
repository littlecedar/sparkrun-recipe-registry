# Board
_Generated 2026-12-01 01:54 ET_

## In flight
| where | owner | what |
|---|---|---|
| census | read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing | read `2026-12-01T06:54:28Z`–`2026-12-01T06:54:31Z` (each node's own `date -u`) on the base census `2026-11-23T16:36:43Z`, **182 h 17 min 45 s** after it: **8 containers, 0 volumes** fleet-wide; **research rank** on `.30`, `.35`; the fenced hosts hold running containers on `.31`, `.32`, `.33`, `.34`, excluded from research accounting; `/v1/models` **200**, `/health` **200** on `.31` |
| pool | — (nobody drives it; head units re-proved each tick) | head: `beegfs-mgmtd` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-meta` **active** (Result success, NRestarts 0, **+0** on the base) · `beegfs-storage` **active** (Result success, NRestarts 0, **+0** on the base); worker unit states and the pool's through-mount reads are not part of this census |
| queue | register snapshot `897b537b…`; both blocks below rendered from it | `mad-science/queue.json` sha256 **`897b537ba942a39b6562f583f45be04032267dcf50f7d546e87dd6496658de14`** read locally: **263 tasks: 252 done, 3 queued, 8 blocked, 0 running — 11 open**; the head clone reads **`897b537b…`**, identical |
| window | **no manual lock** at this read | `.local/fleet-window.lock` is **absent** on the head (read `2026-12-01T06:54:31Z`) |
| campaign | `sparkrun-campaign` — failed, no lease | head user unit `sparkrun-campaign` reads **`failed`** / **`failed`** (`MainPID` **0**, `NRestarts` **0**, **+0** on the base); the lease ledger holds **0 lease(s)** and fence(s) `operator:sparkrun-t1-20261129` |
| lease | **1 fence(s), 0 lease(s)** | the head's repo ledger `.local/fleet-leases.json` (1,968 B, sha **`b856078b…`**, mtime **`2026-12-01 01:54:27.074880536 -0500`** local) holds fence **`operator:sparkrun-t1-20261129`** on `.31`, `.32`, `.33`, `.34` (`fenced_at` `2026-11-30T04:06:27Z`, production serve back online 2026-11-29 (recipe deepseek-v4.1-flash-1017-aneda-tp4-1m-oea, model deepseek-ai/DeepSeek-V4.1-Flash-1017), serve `63f79054c74111b0_ff045dcbd7a4` / image `303302b13ef0`) and **0 lease(s)** |
| publication | tick | fresh census (`2026-12-01T06:54:28Z`–`2026-12-01T06:54:31Z`) written to `2026-12-01T065428Z.json` and composed on the base census `2026-11-23T16:36:43Z`; the queue blocks are rendered from `mad-science/queue.json` sha **`897b537b…`**, and the landed rows from `git log --since=2026-11-23T16:36:43Z` |
| .30 | **live containers** — 1 running, research accounting | `2026-12-01T06:54:28Z` (`spark-41e1`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **911,327,707,136 B avail** (-75,613,818,880, fell) · **2,915,703,111,680 B used** (+75,613,818,880, rose)<br>boot **`2026-11-26T03:00:09Z`** (`btime`), `uptime` **446,059 s**<br>`MemTotal` **127,598,700 kB** (-4), `MemAvailable` **122,351,644 kB** (+345,416), `Cached` **28,101,772 kB** (-38,335,644), `AnonPages` **709,808 kB** (-107,280)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **233** in-window `exec`, oldest `2026-11-30T19:17:55.579344162-05:00 container exec_start: ba`, newest `2026-12-01T01:51:49.506501007-05:00 container exec_die 042d2` |
| .31 | **fenced serve** — excluded from the research census | `2026-12-01T06:54:29Z` (`spark-d325`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **2**, `/v1/models` **200**, `/health` **200**<br>root **1,101,011,959,808 B avail** (-170,607,726,592, fell) · **2,726,018,859,008 B used** (+170,607,726,592, rose)<br>boot **`2026-11-30T00:03:29Z`** (`btime`), `uptime` **111,059 s**<br>`MemTotal` **127,598,704 kB** (+4), `MemAvailable` **15,733,120 kB** (-107,417,364), `Cached` **2,172,064 kB** (-338,720), `AnonPages` **2,291,644 kB** (+2,049,032)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **256** in-window `exec`, oldest `2026-12-01T01:11:35.628610217-05:00 container exec_die 10448`, newest `2026-12-01T01:54:05.703864381-05:00 container exec_die 10448` |
| .32 | **fenced serve** — excluded from the research census | `2026-12-01T06:54:29Z` (`spark-ec1d`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,124,032,086,016 B avail** (-231,790,907,392, fell) · **2,702,998,618,112 B used** (+231,790,907,392, rose)<br>boot **`2026-11-30T00:02:30Z`** (`btime`), `uptime` **111,119 s**<br>`MemTotal` **127,598,640 kB** (+0), `MemAvailable` **15,977,348 kB** (-107,267,760), `Cached` **1,746,652 kB** (-684,120), `AnonPages` **2,050,296 kB** (+1,860,208)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **256** in-window `exec`, oldest `2026-12-01T01:11:36.000556377-05:00 container exec_die 907a5`, newest `2026-12-01T01:54:06.106799952-05:00 container exec_die 907a5` |
| .33 | **fenced serve** — excluded from the research census | `2026-12-01T06:54:30Z` (`spark-3578`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **1,102,939,815,936 B avail** (-123,579,588,608, fell) · **2,724,090,888,192 B used** (+123,579,588,608, rose)<br>boot **`2026-11-30T00:02:29Z`** (`btime`), `uptime` **111,120 s**<br>`MemTotal` **127,598,636 kB** (+0), `MemAvailable` **15,649,404 kB** (-107,599,832), `Cached` **1,744,436 kB** (-687,272), `AnonPages` **2,354,212 kB** (+2,161,996)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **256** in-window `exec`, oldest `2026-12-01T01:11:36.363144525-05:00 container exec_die 165d5`, newest `2026-12-01T01:54:06.533529413-05:00 container exec_die 165d5` |
| .34 | **fenced serve** — excluded from the research census | `2026-12-01T06:54:30Z` (`spark-324e`): `docker ps -aq` **1**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **902,146,822,144 B avail** (-166,423,400,448, fell) · **2,924,883,996,672 B used** (+166,423,400,448, rose)<br>boot **`2026-11-30T00:02:28Z`** (`btime`), `uptime` **111,122 s**<br>`MemTotal` **127,598,704 kB** (+0), `MemAvailable` **15,464,656 kB** (-107,514,504), `Cached` **1,748,196 kB** (-685,888), `AnonPages` **2,562,596 kB** (+2,376,228)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **256** in-window `exec`, oldest `2026-12-01T01:11:36.734954085-05:00 container exec_die 06c60`, newest `2026-12-01T01:54:06.954384618-05:00 container exec_die 06c60` |
| .35 | **live containers** — 1 running, research accounting | `2026-12-01T06:54:31Z` (`spark-383f`): `docker ps -aq` **3**, running **1**, volumes **0**, `:8000` listeners **0**<br>root **881,292,316,672 B avail** (-90,015,088,640, fell) · **2,945,738,502,144 B used** (+90,015,088,640, rose)<br>boot **`2026-11-26T02:59:52Z`** (`btime`), `uptime` **446,078 s**<br>`MemTotal` **127,598,700 kB** (+0), `MemAvailable` **123,165,056 kB** (+237,196), `Cached` **30,201,024 kB** (-85,675,160), `AnonPages` **142,336 kB** (-91,200)<br>ring **256** events all-types (+0), **0** in-window lifecycle and **18** in-window `exec`, oldest `2026-11-30T21:54:15.548399277-05:00 container attach aabbfa3`, newest `2026-12-01T01:51:49.964188988-05:00 container exec_die 804e6` |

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
Window: commits since `2026-11-30T06:54:28Z` — the 24 h before this census.

| time ET | commit | one clause |
|---|---|---|
| 11-30 09:28 | `15ec225a` | Retune Aneda slots to 11 full-window, reply cap 262,144, hold 900 s |
| 11-30 09:41 | `0b757be8` | Aneda launcher: default --hold-s back to 600 s |
| 11-30 10:38 | `5592cced` | State the Aneda OEA arm's 262,144-token reply ceiling in the recipe |
| 11-30 11:08 | `66a2bebf` | Pin the Aneda twins to one slot layout and guard them against drift |
| 11-30 11:11 | `1384d5e1` | Evict the whole Aneda runtime tree before the engine's free-memory query |
| 11-30 11:14 | `25fdb282` | aneda 2.1.0: build from the fork and give the small slots 262,144 |
| 11-30 11:19 | `8a0c6b3d` | aneda 2.1.0: pin the twins to the published digest |
| 11-30 11:31 | `def27cb3` | Record the Aneda 2.1.0 boot receipt and close out the session |
| 11-30 12:48 | `2ef07ab9` | Declare the node-allocation hint on every recipe |
| 11-30 13:57 | `8d018a8a` | Declare each plugin's Python range in its compatibility sidecar |
| 11-30 13:57 | `41b9241f` | Recount test modules and drop the stale unreadable-range note |
| 11-30 13:59 | `5d4c0116` | Describe both plugin modules and how the Python range is read |
| 11-30 17:34 | `344b23ae` | Install the registry plugins as a distribution so sparkrun resolves Python |
| 11-30 17:38 | `b3526ed6` | Document the compat editable install and the update reinstall step |
| 11-30 17:48 | `44c15934` | Restore the plugin distribution as the Aneda relaunch preflight |
| 11-30 18:11 | `68914566` | Rename the Aneda build tree to aneda |
| 11-30 18:22 | `bf03bf50` | Note the aneda/ tree rename as a permanent divergence from upstream |
| 11-30 20:23 | `8eb40f78` | Move the Aneda source tree to src/ and clone it to /aneda |
| 11-30 20:28 | `65ed0238` | Pin the Aneda build's default ref at the src/ rename commit |
| 11-30 23:12 | `f63c3c3e` | aneda 2.1.1: rebuild the fork at the src/ rename |
| 11-30 23:26 | `88f0a556` | aneda 2.1.1: pin the rebuild of the fork at its src/ rename |
| 11-30 23:32 | `96f9e17d` | Record the 2.1.1 boot receipt |
