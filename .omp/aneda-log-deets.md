# Aneda log records: a contract request to sparkrun

**Request, not a patch.** The Aneda stack does not modify sparkrun; this note states what it emits so a maintainer can write parser rules without reading our code. Facts cite **sparkrun 0.4.3**, `src/sparkrun/cli/_monitor_metrics.py` and `orchestration/executors/docker.py` (line numbers from that release; AGENTS.md warns they drift — re-grep after an upgrade).

## 1. What emits it

TP=4 DeepSeek-V4.1-Flash engine (`dsgb10`, `src=engine`) and its Rust front (`dsfront`, `src=front`): one record per event, one line each. The engine writes **stdout** (`fwrite`, line-buffered), the front writes **stderr** (`eprint!`); the launcher merges both (`2>&1`) into one file per node, which must be the path sparkrun tails — `SERVE_LOG_PATH`, `/tmp/sparkrun_serve.log` by default, or the recipe's `source.path` (`log_source.py:35`). sparkrun reads it with `docker exec … tail` (`docker.py:672-702`); `docker logs` is blind to it, since container PID 1 is `sleep infinity`.

`serve()` runs on **rank 0 only**: `main.cpp` sends ranks 1-3 into `follow()` and returns before the serve branch (`main.cpp:777`). So every `stats` and `metrics` record comes from rank 0; ranks 1-3 log only startup, ring and model lines. The front is rank 0's process and hardcodes `rank=0`.

## 2. Grammar

```
ts=<YYYY-MM-DDThh:mm:ss.sssZ> level=<debug|info|warn|error|fatal> node=<host> rank=<0-3> \
  src=<engine|front> event=<noun.verb> [key=value]... [msg="<text>"]
```

- `ts` is CLOCK_REALTIME UTC, milliseconds, literal `Z`; never local time. `node=` is `gethostname`.
- Keys match `[a-z0-9_.]+`; an unquoted value has no spaces or commas (`-`, `.`, `/`, `:` are fine: paths, served names, revisions).
- `msg=` is last, double-quoted, `\`-escaped for `"`, `\`, `\n`, `\t`, `\r`. A record never contains a raw newline, so a native multi-line block folds into one record.
- Additive only: new keys append before `msg=`; existing keys are never reordered or renamed.

## 3. Exact line shapes

`<ts>` is the timestamp above; `<r>` = 0-3; `<model>` = the served name, which is how a steered request is attributed. The serving rank's native reading, every `WEIGHTLESS_STATS_INTERVAL` (default 10 s). It carries **no gated spelling**, so no shipped rule reads it:

```
ts=<ts> level=info node=<host> rank=<r> src=engine event=stats t=<int> rank=<r> tok_out=<int> tok_in=<int> kv_util=<float> kv_hit=<float> draft_accept=<float> queue=<int> engram_hit=<float> engram_used=<float> reqs_stock=<int> reqs_steered=<int> inflight=<float> window_s=<float>
```

`rank=` appears twice — the envelope's, then the native field the engine's stats line has always carried. Not a typo; nothing parses the second one.

The normalized pair, same cadence, **rank 0 only**. **These two spellings are frozen** — they are the only reason a shipped rule can read us:

```
ts=<ts> level=info node=<host> rank=0 src=engine event=metrics #running-req: <int>, #queue-req: <int>, Avg prompt throughput: <float> tokens/s, Avg generation throughput: <float> tokens/s, GPU KV cache usage: <float>%, Prefix cache hit rate: <float>%
ts=<ts> level=info node=<host> rank=0 src=engine event=metrics Avg Draft acceptance rate: <float>%
```

What the fields mean: `#running-req` is `llround(inflight)`, the interval's time-weighted mean requests in flight (not a slot count); `#queue-req` is the wait queue depth; `pp`/`tg` are `tok_in`/`tok_out` over `window_s`; `kv`/`hit`/`spec` are `kv_util`/`kv_hit`/`draft_accept × 100`.

Two records because the engines printing these fields print them on two lines, and a rule anchors on text, not on a record. Per-request and lifecycle — **one line per site**, since several events have more than one shape and a consumer must key on the whole record, never the event name alone:

```
ts=<ts> level=info  node=<host> rank=<r> src=engine event=serve.listen socket=<path> context=<int> store_gib=<float> kept_gib=<float> steer=<0|1> steer_model=<name>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start fleet_node=<host> fleet_file=<path> weights=<path> engram_batch=<int>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start ring_s=<float>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start weights_gib=<float> seconds=<float> gbps=<float>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start drafter=<path> gib=<float> seconds=<float>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start head_s=<float> head_mb=<float> raw_mb=<float> tiles_raw=<int>
ts=<ts> level=info  node=<host> rank=0 src=engine event=engine.start free0_gib=<float> free1_gib=<float> free2_gib=<float> free3_gib=<float>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start disk=0 disk_dir=<path> msg="<text>"
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start msg="<text>"
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.start capacity_gib=<float> disk_path=<path> cap_gib=<float> free0_gib=<int> free1_gib=<int> free2_gib=<int> free3_gib=<int>
ts=<ts> level=info  node=<host> rank=0 src=engine event=engine.start reuse=<0|1> gen0=<hex> gen1=<hex> gen2=<hex> gen3=<hex> run_id=<hex> ms=<float> index_ms=<float>
ts=<ts> level=info  node=<host> rank=0 src=engine event=engine.start capacity_gib=<float> cap_gib=<float> margin_gib=<float> cache_gib=<float> free_host="<free/host pairs>"
ts=<ts> level=info  node=<host> rank=<r> src=engine event=glp.load path=<path> ms=<float>
ts=<ts> level=info  node=<host> rank=0 src=engine event=glp.load directions=<int> layers=<int> alpha=<float> mb=<float>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=spec.cfmlp path=<path> hash=<hex> dbg=<int>
ts=<ts> level=info  node=<host> rank=<r> src=engine event=engine.mem free_gib=<float> host_gib=<float> resident_gib=<float> msg="<text>"
ts=<ts> level=fatal node=<host> rank=<r> src=engine event=fatal msg="<text>"
ts=<ts> level=debug node=<host> rank=<r> src=engine event=turn req=<id> ops_ms=<float> ops_gpu_ms=<float> chunks=<int> pf0_ms=<float> pf1_ms=<float> pf2_ms=<float> pf3_ms=<float> rows_ms=<float> tail_ms=<float> dec1_ms=<float>
ts=<ts> level=debug node=<host> rank=<r> src=engine event=batch n=<int> steps=<int> ms=<float> step_ms=<float> msg="<text>"
ts=<ts> level=info  node=<host> rank=0 src=engine event=req.done req=<id> session=<hex> model=<model> prompt=<int> reused=<int> prefill_ms=<float> prefill_tps=<float> gen_tokens=<int> gen_ms=<float> gen_tps=<float> stop=<word> store_mib=<float> positions=<int> snapshots=<int> slices=<int> paused_s=<float> resume_ms=<float> batched=<int> how=<word>
ts=<ts> level=info  node=<host> rank=0 src=front event=req.done req=<id> session=<hex> model=<model> prompt=<int> cached=<int> completion=<int> finish=<word> ttft_s=<float> gen_tps=<float> status=200 stream=<0|1>
ts=<ts> level=debug node=<host> rank=0 src=front event=req.plan req=<id> msg="<text>"
ts=<ts> level=warn  node=<host> rank=0 src=front event=req.refused status=<int> req=0 msg="<text>"
ts=<ts> level=info  node=<host> rank=0 src=front event=stats t=<int> queue=<float> reqs_stock=<int> reqs_steered=<int>
```

`req.done` comes from both sides with different fields: the engine's has `prefill_ms`/`prefill_tps`/`gen_*`, the front's has `cached`/`completion`/`finish`/`ttft_s`. Both carry `model=`, the served name. `req.plan`, `turn` and `batch` are `debug`, off by default (`DSGB10_LOG_LEVEL`, `DSFRONT_LOG_LEVEL`, default `info`). The front's `stats` shares the event name with the engine's but has its own four fields.

## 4. Cadence, types, traps

- `stats` and both `metrics` records every 10 s; `req.done` once per request. All from rank 0.
- `#running-req`/`#queue-req` are integers; throughputs and percentages are floats with one decimal.
- Never print a sign in a gated field: `_NUM` is `\d+(?:\.\d+)?` (`:223`), so `-1.0` matches as `1.0` — a silent wrong value rather than a miss.
- `stats` passes the gate pre-filter only by accident: `draft_accept` contains the substring `accept`, so the line reaches the regexes, where **no rule matches any of its fields**. It contributes nothing — that gap is the whole reason `event=metrics` exists.

## 5. What the shipped parser needs

`_GATES` (`:301-313`) is a **substring pre-filter over the whole line**: a line with none of the eleven gates is dropped before any regex runs (`:369`), so a record prefix and extra fields are free but a gated field must appear **verbatim**. Every `_RULES` entry (`:245-296`) is `pattern.search(text)` with **group 1** the value (`:374`) — ratio rules take groups 1 and 2 — so no line-start anchor is needed and no spelling, spacing or separator change survives.

```
label  key    gate               rule (group 1 = value)                    agg
tg     gen    "throughput"       Avg generation throughput: (NUM) tokens/s  sum
pp     prompt "throughput"       Avg prompt throughput: (NUM) tokens/s      sum
jobs   run    "#running-req"     #running-req: (\d+)                       sum
queue  queue  "#queue-req"       #queue-req: (\d+)                         sum
kv     kv     "KV cache usage"   GPU KV cache usage: (NUM)%                max
hit    hit    "hit rate"         Prefix cache hit rate: (NUM)%             max
spec   accept "accept"           Avg Draft acceptance rate: (NUM)%         max
```

`_METRICS` (`:195-203`) fixes that order and the label spellings; `_KINDS` (`:207`) fixes sum-vs-max. The `agg` column is the monitor's cross-source rule and does not apply to us: the metrics bridge is behind `if (m_.rank() == 0)`, and only rank 0 serves, so **one source** emits it. The vLLM-wording rules `Running: (\d+) reqs`/`Waiting: (\d+) reqs` (`:249-250`, plus `Pending:` at `:251`) fire only as passengers on a line that also carries a gate (the one-line vLLM form carries `throughput` and `KV cache usage`); no gate matches a bare `Running:` line, so they never fire for us. Our counts use the `#running-req:`/`#queue-req:` spellings at `:259-260`, which are gated themselves.

## 6. What the monitor does with it

Sources are `(host, container)` pairs (`_monitor_tui.py:1090`, `:1118`). One poll per 30 s (`METRICS_TRACK_INTERVAL_S`, `_monitor_tui.py:503`) reads a 500-line tail and commits **one ring point per source per metric** = the mean of that source's window samples (`commit()`, `:464-487`) — three samples per point at a 10 s cadence. `history()` (`:489-509`) aggregates across sources: non-percentage metrics **sum**, percentage metrics take the **max**; 120 points default = one hour at 30 s.

That rule is true of the monitor but does not apply to our numbers, because exactly one source emits them. So `tg`/`pp` are the engine's own rate over the interval, `jobs` is the rounded mean in flight, and `kv`/`hit`/`spec` are rank 0's readings — `kv` is one rank's pool occupancy, not a fleet total. A second contributing source would add throughputs and keep the fullest or best percentage, which is exactly why the bridge is rank 0 only.

## 7. Fields no shipped rule reads

The engine `stats` keys (`t`, `tok_out`, `tok_in`, `kv_util`, `kv_hit`, `draft_accept`, `queue`, `engram_hit`, `engram_used`, `reqs_stock`, `reqs_steered`, `inflight`, `window_s`), the front `stats` keys (`t`, `queue`, `reqs_stock`, `reqs_steered`), and every `req.done` field. Checked one by one against `_RULES`: `kv_util=` is not `GPU KV cache usage:`, `kv_hit=` is not `Prefix cache hit rate:`, `draft_accept=` is neither `draft acceptance = ` (`:287`) nor `accept rate: ` (`:273`), `engram_hit=` is not `hit rate: `, and `queue=`/`t=`/`prefill_ms=`/`gen_tps=` match nothing. Each is inert until a consumer adds a gate spelling and a rule:

- `reqs_steered` + `reqs_stock` (front): one gate, two rules, a ratio kind (like `#new-token`/`#cached-token` at `:274`) → a sparkline of the steered fraction, the number that says whether the steering path is exercised at all.
- `engram_hit`/`engram_used` (0-1 fractions): `(NUM)` with `scale=100.0` and a pct kind → bank hit rate and occupancy beside `hit`; occupancy is the early signal that the bank is filling before it evicts.
- `inflight` (float): `jobs` is its rounded value, so a rule on `inflight=` shows the unrounded mean in flight.
- `window_s`: not a metric; it states the interval the rates were computed over, so a counter divided by it is a rate.
- `prefill_ms`/`prefill_tps` (engine) and `ttft_s`/`gen_tps` (front): not a sparkline. Needs a rule pair plus per-request state to plot time-to-first-token against decode rate — a stacked prompt/generation chart, not a ring series.

## 8. Verifying the contract on a live serve

The serve log is a file inside the container (path per §1), so `docker logs` shows nothing. One `tail | grep` per shape, on rank 0 after a request:

```
docker exec <ctr> tail -n 2000 /tmp/sparkrun_serve.log | grep -m1 'event=stats t='
docker exec <ctr> tail -n 2000 /tmp/sparkrun_serve.log | grep -m1 'event=metrics #running-req:'
docker exec <ctr> tail -n 2000 /tmp/sparkrun_serve.log | grep -m1 'Avg Draft acceptance rate:'
docker exec <ctr> tail -n 2000 /tmp/sparkrun_serve.log | grep -m1 'event=req.done req='
```

`event=stats t=` matches twice — engine and front; only the engine's is scraped. On ranks 1-3, `grep -c 'event=metrics'` is 0 by construction.

A parser-level check needing no serve:

```
python3 -c 'from sparkrun.cli._monitor_metrics import RuntimeMetricsScraper as S; \
s=S(); s.observe(("h","c"), "<one metrics line>"); s.commit(); print(s.latest("tg"), s.latest("kv"))'
```

Then the live monitor: `sparkrun cluster monitor` (`_cluster.py:858`) parses all seven indicators
(`jobs queue pp tg kv hit spec`) as soon as the first metrics line lands. On a light, unique-prompt
load `queue`/`kv`/`hit` stay at 0; they move under queueing, a large prompt (37.6k tokens → KV 0.4 %)
and a repeated prompt (prefix hit 100 %). A missing indicator is still an absent field or a changed
spelling; the map in §5 says which.

---

**If this changes:** the record grammar is additive only (fields appended, never reordered) and the two `event=metrics` spellings are frozen. Any change to either lands here first, with the sparkrun version it was verified against.
