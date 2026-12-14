# aneda-launcher

Pre-exec staging and the per-node launcher for the aneda arm — the picom (`dsgb10`)
stack forked for this registry's GLP steering patch series:
[`recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml`](../../deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml).

The engine is [Picom-code/pico-dgx-ds4](https://github.com/Picom-code/pico-dgx-ds4) at
`22a39ac2` (v2.0, MIT): a from-scratch C++/CUDA TP=4 engine with its own Rust front-end
(`dsfront`) and its own RDMA ring. It is not an SGLang/vLLM server, one process runs per
node, and all four processes take the same argv except `--rank`.

## What runs where

`run.sh` (pre_exec, root, before the serve command) stages what is environment-shaped:

- resolves the fabric from sparkrun's own detection (devices, /24s, GID index), derives
  this node's rail tail from its RoCE GID, and publishes both to `fabric.env` for the
  serve phase;
- renders `/cache/runtime/aneda/fleet.conf` only when `ANEDA_RANK_TAILS` is supplied
  (the override path); otherwise `launch.sh` assembles the list first — the engine's own
  contract (`engine/comm/fleet.cpp` upstream): the four device names must exist by exact
  `ibv` name, one IPv4 per netdev (each device's GID at `GID_INDEX` must equal it), and
  all four ranks' `NEXT`/`PREV` addresses;
- creates the runtime directories, with no key: auth is off by default because the
  network's fronting proxy owns authentication, and `dsfront` serves keyless
  (`ANEDA_AUTH=1` restores the mode-600 key and `--api-key-file`);
- before it creates anything, refuses a `/cache/runtime` that is not sparkrun's
  runtime-cache bind mount (same filesystem as `/` = the container overlay): with the
  cache disabled (`SPARKRUN_NO_RUNTIME_CACHE`, `runtime_cache.enabled: false`) the
  130 GB/rank of converted artifacts would land in the overlay and vanish on exit.

`launch.sh` (the container command, one container per rank) is the launcher:

- rank 0: prepares rank 0's artifacts, starts the engine, waits for its socket, then
  runs `dsfront` in the foreground and stops the engine on `SIGTERM`;
- ranks 1-3: prepare their artifacts and run the engine as a supervised child, ending
  the container with its engine rc (a fatal path, never a keeper).

## The tail list assembles itself

`ANEDA_RANK_TAILS` is no longer an operator input, and supplying it is only an
override. sparkrun hands a recipe no host list (`sparkrun/core/env_templates.py:19`
`LAUNCH_FIELDS` is a closed set), but the pre_exec hook environment carries what the
exchange needs:

```python
# sparkrun/orchestration/hooks.py:110-125 (build_hook_env)
        "SPARKRUN_NODE_RANK": str(rank) if rank is not None else "",
        "SPARKRUN_NODE_HOST": "" if control else host,
        "SPARKRUN_HEAD_HOST": head_host,
        "SPARKRUN_CLUSTER_ID": context.cluster_id,
        "SPARKRUN_RUNTIME_CACHE_DIR": "" if control else cache_dir,
```

`run.sh` therefore derives only its **own** rail tail (from its RoCE GID at the index
sparkrun injects), validates an explicit `ANEDA_RANK_TAILS` against it when one is
given, and publishes `fabric.env` — fabric `/24`s, devices, GID index, this rank, its
tail, `SPARKRUN_HEAD_HOST`, and the exported `HF_HOME`. `launch.sh` runs concurrently on
all four nodes (sparkrun starts the head at step 6 and the workers at step 7 without a
gate here, because `native_rendezvous_port` is `None` at `tp` 1), so the exchange happens
there: rank 0 collects the three peers' tails over TCP on **port 19110** (8000 is
`dsfront`, 18620 the engine's ring bootstrap, 25000 sparkrun's torch gate) and answers
each with the assembled list. Containers run on the host network
(`orchestration/executors/docker.py:270`, `network: "host"`), so a bind on the
management address is reachable from the peers. A missing rank at the 300 s deadline
aborts with its name; the engine never starts on a partial list.

`--model`: sparkrun passes a prepared container path when model distribution ran, or the
repo id when a profile disabled it; the cache root is the exported `HF_HOME`, never a
guessed `/cache`.

It replaces upstream's `service.sh`, whose only irreplaceable job is starting ranks 1-3
over ssh — impossible when sparkrun owns one container per node. What it keeps from
`service.sh`: the page-cache drop before the engine starts (on GB10 a CUDA allocation
sees only free pages), the 100 GiB `MemAvailable` gate, and the same engine argv. What it
drops: the ring lock, restart supervision and kept sessions — a sparkrun arm is one
dedicated serve and sparkrun's lifecycle owns restarts.

Both paths also pass a fail-closed RDMA gate before the engine starts: `ibv_devices`
must list both devices the fleet file names, or the launcher dies naming the device
and the container's RDMA user space. That is the 2026-11-17 shape — an image with
`libibverbs` but no `ibverbs-providers` aborted on every rank with
`RDMA device <name> not found` after the one-time artifact work.

## First boot prepares the per-rank artifacts

The engine does not read the HF checkpoint. It reads a per-rank weight file
(`dsw_convert`, 72.38 GiB) and per-rank Engram shards (`engram_pack`, 50.7 GB) plus a
518,048-byte hash map. Those are built from the pinned checkpoint on first boot, in the
container, once per node, and reused afterwards from `/cache/runtime/aneda/` (node-local,
so each node keeps only its own rank's files, ~130 GB):

| artifact | producer | marker |
|---|---|---|
| `weights/rank<r>.dsw` | `dsw_convert --ckpt … --rank r --out …` | `rank<r>.dsw.ok` |
| `engram/engram-l1-r<r>of4.bin`, `engram-l14-r<r>of4.bin` | `engram_pack … r` | `engram/rank<r>.ok` |
| `engram/engram_hashmap.bin` | `make_hashmap_stdlib.py` | included in `rank<r>.ok` |

`ANEDA_VERIFY=1` additionally runs `dsw_verify` (every byte of the weight file un-tiled
and compared: ~200-400 s) before the marker is written. The readiness budget in the
recipe covers the first boot; later boots start in minutes.

A failed conversion exits non-zero, so sparkrun sees a dead arm instead of a serve that
silently used a stale artifact.

The sizes a completed stage left (`weights_bytes`, `engram_bytes` and the marker mtimes,
in `staging.rank<r>.json`) are compared before the markers are trusted on the next boot:
a short file beside a live marker is reported as a `PARTIAL artifact` at its measured
size and the markers are dropped, so the stage re-runs loudly instead of serving the
truncation. `staging_record.py` is the stdlib helper that writes and compares it.

## First boot after the fork

The runtime-cache leaf is keyed by `model@revision`, so this arm has its own leaf; inside it
the artifact root above moved from `picom/` to `aneda/` when the launcher was forked. On
every node that ran the arm before the fork, move the converted tree once — it is root-owned
by design, and nothing else reads that leaf (the one holding `aneda/`, under sparkrun's
runtime cache):

    sudo mv <leaf>/picom <leaf>/aneda

Never copy it from the Picom arm's leaf: `prepare_weights` compares `.ok` against the model id
only, not the revision, so a cross-leaf tree would be reused under the wrong revision. After
the first boot a warm boot (marker matched, no conversion) looks like this: `grep -c
'converting '` in the rank log is `0` — a `converting` line means the move did not land —
and each rank logs one `event=engine.start … weights_gib=72.38 seconds=…` record. `weight
file ready` appears only when a conversion actually ran, so it is evidence of a rebuild, not
of a healthy reuse.

## Knobs

All are env (recipe `env:` or `-o env.KEY=value`):

| key | default | meaning |
|---|---|---|
| `ANEDA_AUTH` | `0` | `0` = `dsfront` runs keyless (`/v1/models` and `/v1/chat/completions` accept no bearer); `1` requires the generated key via `--api-key-file` |
| `ANEDA_RANK_TAILS` | empty (assembled) | override only. Empty = the launcher exchanges the four tails at serve time (see above) and renders `<ANEDA_FABRIC_A>.<tail>` / `<ANEDA_FABRIC_B>.<tail>`; an explicit list pins it and every node's own entry is checked against its rail GID, failing closed on a mismatch |
| `ANEDA_DEV_A` / `ANEDA_DEV_B` | sparkrun's `NCCL_IB_HCA` | the two RDMA devices, lower /24 first; derived from the active HCAs sparkrun detects, each device's netdev IPv4 taken from its own RoCE v2 GID |
| `ANEDA_FABRIC_A` / `ANEDA_FABRIC_B` | derived | the two f0 /24s, from the same GIDs; never stored in the tree |
| `ANEDA_GID_INDEX` | sparkrun's `NCCL_IB_GID_INDEX` under a non-`ring` topology, else derived | RoCEv2 GID index; sparkrun emits `NCCL_IB_GID_INDEX` only when cluster interconnect topology is not `ring` (the ring path emits its own overrides), so under `ring` the value is always derived from the device's first IPv4-mapped RoCE v2 GID and the mod's /24 check is the only guard; `-1`/absent falls back to that same GID, and both devices must carry the declared /24 at that index |
| `ANEDA_RING_DIRECT` | `2` | switch mode: every rank writes to all peers itself (no relay); `0` for a cabled ring |
| `ANEDA_ENGINE_ARGS` | this arm's shipped line | engine argv, minus `DSGB10_OEA` (see below); the recipe sets the same. The engine parses strictly — an unknown token is `unknown argument <x>` and a start-time exit on every rank, and there is no `--help` |
| `ANEDA_OEA` | empty | opt-in lossy batch-aware MoE re-route (`4,12,9` upstream); empty = strictly lossless |
| `ANEDA_VISION` | `1` | run the checkpoint's ViT side encoder (tools/vision) on rank 0 and give `dsfront` `--vision-addr`; `0` refuses images (400) |
| `ANEDA_VISION_PORT` | `18950` | encoder's loopback port (same address in `--vision-addr`) |
| `ANEDA_VISION_CMD` | the image's encoder | override the encoder command; `--host 127.0.0.1 --port <ANEDA_VISION_PORT>` is appended |
| `ANEDA_STREAM_TOOL_ARGS` | `1` | upstream PR #7: stream a tool call's name early and its arguments as they arrive; `0` is the pre-PR single chunk |
| `ANEDA_MAX_TOKENS` | `262144` | `dsfront --max-tokens`: the default *and* the hard cap on one reply's generated tokens (upstream clamps a larger request, never refuses it). The vendor's maximum; the four big slots hold the full 1,048,576 positions and the twelve small ones 262,144, so a request that omits the field claims a big slot and needs a prompt up to 786,432 |
| `ANEDA_HOLD_S` | `600` | `dsfront --hold-s`: how long a request waits while the engine is down (a ring lend or a restart) before it is answered 503 with `Retry-After: 60` |
| `ANEDA_FRONT_ARGS` | empty | extra `dsfront` args |
| `ANEDA_MIN_AVAIL_GIB` / `ANEDA_MIN_DISK_GIB` | `100` / `150` | fail-closed start gates |
| `ANEDA_ENGINE_READY_S` | `900` | rank 0's socket wait |

The log knobs are under [Log records](#log-records).

## Log records

The engine, the front-end, the vision encoder, the launcher and the mod write one record per
line (the logging patch, `recipes/ds4/aneda-structured-logging.patch`, applied by the image
build):

```
ts=<UTC ISO-8601 ms> level=<debug|info|warn|error|fatal> node=<host> rank=<0-3> src=<engine|front|vision|launcher|mod> event=<noun.verb> [key=value]... [msg="<text>"]
```

`msg=` is last, quoted and escaped, so a record never contains a raw newline. The one-time
artifact tools (`dsw_convert`, `engram_pack`, `evict_cache.py`) print bare text; the filtered
streams stamp every line.

**Sinks.** Container stdout is the live stream: sparkrun captures it to the node's
`/tmp/sparkrun_serve.log`, which `sparkrun logs`, the boot watchdog and the receipt tools
read. Each rank also keeps a copy under `/cache/runtime/aneda/logs/` — `rank.<r>.log` for the
engine and launcher lines, plus `front.log` (dsfront) and `vision.log` (the encoder) on
rank 0. Vision is a plain tee, unfiltered; the engine and front streams pass through the
filter first.

**The filter.** `logprefix.py` runs once per stream. A line that does not start with `ts=`
gets the envelope with `event=log.line` and its original text appended verbatim; a stamped
line passes through untouched, so the in-process records flow through the same pipe. A crash
restarts the filter after 0.2 s and loses only the gap's bytes; a closed downstream (the
container stopping) exits 0 and ends the loop. Launcher and mod lines are stamped in bash as
`event=launcher.log` and `event=mod.log`; the mod's own copy is
`/cache/runtime/modlogs/aneda-launcher.log`.

**Retention.** `rotate()` runs once at launch, before the streams open: `rank.<r>.log` and
rank 0's `front.log` shift to `.1`…`.KEEP`, and older generations are pruned. Each stream
file then has its own 60 s ticker calling `rotate_live()`: once the live file passes
`ANEDA_LOG_MIB`, it shifts the generations up, copies the live file to `.1`, and truncates it
in place — copy-then-truncate keeps the writer's append fd on the live inode, and a failed
copy retries on the next tick. The live filename never changes.

| knob | default | meaning |
|---|---|---|
| `ANEDA_LOG_MIB` | `16` | single-boot size cap (MiB), enforced by the 60 s `rotate_live()` ticker |
| `ANEDA_LOG_KEEP` | `3` | generations kept beside the live file |
| `DSGB10_LOG_LEVEL` / `DSFRONT_LOG_LEVEL` | `info` | engine / front record level; `req.plan`, `turn` and `batch` are `debug`; an unknown value warns (`log.level`) and falls back to `info` |

**Events (closed set).** `src=engine`: `batch`, `comm.up`, `engine.mem`, `engine.start`,
`fatal`, `glp.load`, `glp.refused`, `log.level`, `metrics`, `model.cert`, `model.moe`, `model.slots`,
`moe.oea`, `prefill.buffers`, `req.cold`, `req.done`, `req.drafts`, `req.error`, `req.images`,
`req.restart`, `sample.relax`, `serve.connect`, `serve.disconnect`, `serve.evict`,
`serve.keep`, `serve.kept`, `serve.listen`, `serve.refused`, `serve.spill`, `serve.stop`,
`serve.unspill`, `spec.cfmlp`, `spec.graph`, `spec.head4`, `spec.sim`, `state.evict`,
`state.keep`, `state.kept`, `state.room`, `state.spill`, `state.unspill`, `stats`, `turn`,
`watchdog.abort`, `wave.priorities`, `wave.probe`. `src=front`: `front.admin`,
`front.config`, `front.dump`, `front.engine`, `front.gate`, `front.listen`, `front.sessions`,
`front.start`, `front.stop`, `log.level`, `req.done`, `req.plan`, `req.refused`, `req.stop`, `stats`.
`src=vision`: `vision.exit`, `vision.log`, `vision.start`. `src=launcher` / `src=mod` / the
filter: `launcher.log`, `mod.log`, `log.line`.

**Is it stalled?** `stallprobe.py` (stdlib, beside this README) decides a silent stall
from two samples of the rank log's size plus the endpoint, in one line. The predicate is
two-signal: a byte-flat log **with no endpoint answer** is `state=stalled`; a byte-flat log
**behind a 200** is `engine-wedged` (the shape the 2026-12-13 boot hid behind a live
front-end); a flat run shorter than one interval is `state=quiet`; a growing log is progress
whatever GPU utilisation reads (a 3.5-minute prefill at 96 % was normal). The line carries
`oea=` — `ANEDA_OEA` `unset`, `""` or its value — because the documented falsifier for a
steady-state stall is a boot with `ANEDA_OEA=""`. In rank 0's container:
`python3 /workspace/mods/aneda-launcher/stallprobe.py --port <port>`. On the node (the guard
ships the file, so it never drifts from this one):
`python3 stallprobe.py --dump --root <host runtime dir>` captures the wedged engine's gdb
backtrace, task states, `nvidia-smi` and last 200 records into `<root>/stalls/<ts>/`.

**When a serve dies.** `fail_container()` ends the container with the failing process's rc
on every fatal path (`die`, a non-zero engine/front exit; never `on_term`, never the vision
loop, whose rc is a restart). Before exiting it TERMs the producers, drains the recorded
filters on their FIFOs (10 s bound; `flush=timeout` when a producer will not release the
pipe) and stages `rank.<r>.log*`, rank 0's `front.log*`/`vision.log*`, the fatal records and
the `rc`/`flush=` marker into `${ROOT}/postmortem/<cluster-id>/<ts>/` — the mounted host
ext4, never `/cache/huggingface`. The directory is chowned to the cache owner before
anything is written, because the host guard pulls it as that user; mode 0750, newest 8 per
node. Ranks 1-3 run the engine as a supervised child, so their container exits with it
instead of staying `Up` on a dead serve.

**The guard and the keeper.** `tools/aneda-serve-guard.py` samples every 30 s, runs the
dump for a wedged engine, and pulls the staged postmortem into
`.scratch/aneda-serve-guard/postmortem/<cluster>/<ts>/` with a verified manifest before any
restart. `autofactory`'s `fence-keepalive` task asks the fence's own `healthy_check` on the
head node: a recipe fence records its served **port** in the fence record (the API's one
legal extra beside a recipe), and the derivation turns it into an endpoint `curl` — never
`sparkrun status`, which a keeper PID 1 can keep green while the serve is dead. A failed
probe records a deduplicated troubleshooting case, then stops and starts through the gap
runner: single-flight, at most 3 starts in a rolling hour, 60/300/900 s backoff, and no
start while the queue is paused or inside this fence's own gap window. A refused start (the
recipe revision gate) marks the case `blocked` with the refusal; the first healthy probe
closes it with the receipt.

The guard is a detached job of the session that started it: it does not survive
a workstation reboot or a logout. Re-arm it with

    setsid nohup python3 -B tools/aneda-serve-guard.py \
      --host red@<rank0> --host red@<rank1> --host red@<rank2> --host red@<rank3> \
      --api http://<rank0>:8000/v1/models >> .scratch/anedafix/guard.out 2>&1 &

`systemd-run --user --unit aneda-serve-guard --collect` with that argv is the
durable form this workstation already uses for its scratch observer, and it
re-arms across a reboot once the unit is enabled.

## Patch series integrated (image side)

The image (see `recipes/ds4/Dockerfile.aneda-ds41f`) applies a tracked patch series over the
v2.0 source pin: PR #7 (`--stream-tool-args`), the steering series and PR #40. v2.0 ships the
vision encoder (tools/vision) and no service runner is patched in. The launcher implements this
arm's half:

- **Vision.** `launch.sh` starts the encoder on rank 0 *before* the engine, so its
  weights load while the engine does; it restarts on exit after 2/10/60/300/900 s and is never
  counted as a serve failure (text requests are unaffected); it lives through engine restarts and
  is stopped with the front-end on `SIGTERM`. `dsfront` gets `--vision-addr 127.0.0.1:18950`.
  The encoder's restart loop is this arm's own; it does not run `service.sh`.
- **Streamed tool arguments (PR #7).** `launch.sh` passes `--stream-tool-args` by default. The
  flag is opt-in upstream because a call that is cut off leaves its client with unfinished
  arguments; `ANEDA_STREAM_TOOL_ARGS=0` restores the single-chunk behaviour.

## Switched fabric: why `NEXT_DEV* == PREV_DEV*`

Upstream's reference fleet is a cabled ring: port f0 faces rank r+1, port f1 faces
rank r-1, two RDMA devices per port (one per PCI domain). On this fleet's ConnectX-7
both **f1 ports are down** and the fabric is one switch, so the ring's two directions
ride the same two f0 devices (`NEXT_DEV0 == PREV_DEV0`, `NEXT_DEV1 == PREV_DEV1`), and
each rank's `NEXT_IP* == PREV_IP*`. The
engine accepts that shape (one QP per role, the GID check passes because each address is
on the named device); the TCP 18620 bootstrap binds rank r's `PREV_IP0` and dials rank
r+1's `PREV_IP0`, which is the same /24, one L2 domain on the switch. `DSGB10_RING_DIRECT=2`
then removes the ring relay entirely.

This is the arm's open commissioning gate: upstream has no switched-fabric deployment, and
neither 2026-11-17 boot ran `ring_test` — the engine starting shows it accepts the shape, not
that every link and collective is clean.

## Ownership

`launch.sh` and the engine run as root in the container, so the artifacts under
`/cache/runtime/aneda` stay root-owned by design; the mod reowns only the log directory
it shares with sparkrun's mod harness. Nothing under the cache is read by a user process.
