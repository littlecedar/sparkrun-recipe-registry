# Boot-time (TTR) study

A ledger of measured boot times across this registry's arms, split into the phases the
engine's own log times, with the levers the receipts support and the ones they do not.
Append dated sections; never rewrite an earlier entry. Claims cite a receipt or a log line.

Scope: `ttr_s` as the factory records it — the boot watchdog's elapsed seconds from arming
(which requires a live container) to the first `healthy` probe (`watchdog.py:798-802`).
Image pull and container create are therefore *outside* every number here.

## 1. Inventory and exclusions — 2026-12-09

Source: every `receipt.json` under `~/.local/share/autofactory/receipts/*/run-*/`, with the
`serve-live-*.log` beside each run and the run's own `remote-stage/recipes/` copy (the recipe
as booted, not today's tree).

| pool | n |
|---|---|
| receipts | 162 |
| with `ttr_s` | 136 |
| with `ttr_s` and `boot_verdict=healthy` | 100 |
| with `ttr_s`, not healthy | 36 |
| excluded: no `ttr_s` | 26 |
| serve-log paths recorded | 6,624 (all present) |
| distinct `serve-live-*.log` | 148 |

The 26 excluded carry no `ttr_s` (17 `preflight_failed`, 9 other non-boots). The 36
non-healthy rows are kept out of every distribution and used only as slow-boot evidence:
23 `dead`, 6 `dead_candidate`, 6 `launcher_exited`, 1 `stalled`.

**Trap.** The two "fastest" raw rows (1.5 s, 12.5 s) are `launcher_exited`: they time a
launcher exit, not readiness. Filter `healthy` first, always.

## 2. Distribution — healthy only, n=100

| stat | TTR s |
|---|---|
| min | 23.7 |
| p25 | 127.3 |
| median | 267.4 |
| p75 | 699.6 |
| max | 1055.6 |

| engine | n | median | min | max |
|---|---|---|---|---|
| llama.cpp (GGUF) | 6 | 29.6 | 23.7 | 69.8 |
| picom / TensorFold | 4 | 36.1 | 29.2 | 44.5 |
| transformers | 19 | 46.4 | 34.9 | 173.7 |
| vLLM | 62 | 442.8 | 126.8 | 855.6 |
| sglang | 9 | 894.7 | 719.2 | 1055.6 |

| arm (recipe basename) | n | median | within-arm spread |
|---|---|---|---|
| hy-mt3-30b-a3b-q4km-llamacpp | 4 | 29.6 | 22.8 |
| mistral-multimodal-embed-1b | 14 | 35.6 | 11.7 |
| deepseek-v4.1-…-picom-tp4-1m | 4 | 36.1 | 15.3 |
| qwen4-35b-a3b-nvfp4-solo-vllm | 3 | 267.8 | 98.3 |
| nemotron-3.5-super-vl-120b | 8 | 438.0 | 121.3 |
| qwen4-35b-a3b-bf16-fp8kv | 5 | 679.4 | **323.8** |
| mimo-v2.6-flash-rl-309b | 15 | 760.2 | 216.0 |
| lingsante-3.1-flash-mxfp4-tp4 | 6 | 904.4 | 161.8 |

The within-arm spread reaches 324 s — wider than any plausible single-knob delta. Unpaired
arm-vs-arm TTR is a ranking of models and images, not of boots; only paired same-window
boots price a lever.

## 3. Normalisation rule

- **Weights GiB = total checkpoint bytes at the pinned revision** (sum of `*.safetensors` /
  `*.gguf` in the snapshot); `TTR/GiB = ttr_s / total_GiB`.
- **Never divide by a per-rank figure.** Measured: an sglang TP4 arm logs `mem usage=4.5 GB`
  per rank; dividing naively gives 199-232 s/GiB against vLLM's 10.8 s/GiB. The 20x is the
  TP divisor, not the engine. Multiply any per-rank number by TP before comparing.
- Cross-checks available in logs: vLLM `Model loading took X GiB`, llama.cpp
  `load_tensors: … size = X MiB`, picom `X GiB of weights in Y s`.
- Coverage measured: 68/100 healthy receipts carry a usable engine weight line. The other
  32 (19 transformers, 6 llama.cpp, 4 picom, 3 other) need manifest bytes; a row that has
  neither is marked unnormalised rather than estimated.

## 4. Decomposition — five arms, no boots needed

Each arm's largest `serve-live-*.log`, split on the lines the engine itself times. All
claims below are quoted from those logs.

| role | engine | n | TTR s | dominant phase |
|---|---|---|---|---|
| small | transformers | 14 | 35.6 | weight load 28.3 s |
| large | vLLM TP2 | 15 | 760.2 | weight load 520.3 s |
| EXL3/TF | picom TP4 | 4 | 36.1 | none: pool read 8.5 s |
| GGUF | llama.cpp | 1 | 69.8 | weight load 65.6 s |
| draft | sglang | 2 | 737.5 | weight load 380.9 s + graphs 41 s |

**small** (`embed-…/run-fca53490c239`): `[mistral-embed] loaded … on cuda in 28.3 s`, then
`listening on 0.0.0.0:8010`. Nothing else is timed: no graph capture, no JIT. 7.3 s of the
35.6 s sits outside the engine (launcher, probe interval).

**large** (`item-5fccc968600a/run-055cf6968f09`, node_1): `Enforce eager set, disabling
torch.compile, CUDAGraphs, and JIT kernel warmup`, then `Model loading took 83.17 GiB memory
and 520.287962 seconds`. 520 s of 760 s is checkpoint read; the arm is already eager, so
graph capture is zero and the remainder is engine start plus the probe.

**picom** (`item-1521f10215af/run-06d374627a8a`): `ring up after 0.8 s`, `72.38 GiB of
weights in 8.5 s (9.09 GB/s)`, `ready after 13 s`, `engine ready`. 42.7 s TTR means ~30 s
outside the engine — rendezvous, the web front, and the probe. The weights are read from a
pre-sharded pool over RDMA, which is why a 552B checkpoint costs 8.5 s.

**GGUF** (`item-7f3b6c0261a3/run-0574e55ca575`): llama.cpp's `M.SS.mmm` prefix is elapsed
since process start, so the phase deltas are exact — open `0.00.395`, draft model
`1.01.818`, `loaded multimodal model` `1.06.005` (65.6 s), chat template `1.06.242`,
`listening` `1.06.242`. TTR 69.8 s leaves 3.5 s of probe lag.

**draft** (`item-16470cc1f0e4/run-3fe9d0f5f6d0`): `Init parallel ends. elapsed=0.28 s`,
`Load weight end. elapsed=380.93 s`, draft `elapsed=6.67 s`, prefill graph `elapsed=34.30 s`,
verify graph `elapsed=6.95 s`. The draft head costs 6.7 s of load and ~41 s of capture; the
82 s between the last capture and TTR is startup and probe.

Scaling: the dominant phase in four of five arms is weight load, and it scales with bytes
per rank and with the rank count (TP2 reads 83 GiB per worker). It does *not* scale with JIT
in this corpus: the one arm that disabled compile and graphs was the slowest.

## 5. Levers

| lever | status | evidence |
|---|---|---|
| prepacked pool + RDMA | measured | picom 72.38 GiB in 8.5 s = 9.09 GB/s |
| weight load dominates | measured | 4 of 5 arms, §4 |
| cold vs warm page cache | unproven | the shipped `drop-caches` mod is inert |
| eager bundle (graphs+compile+JIT) | unproven | 0/136 vLLM boots pass eager |
| `--skip-server-warmup` | unproven | 0/136 boots pass it |
| `--load-format` (fastsafetensors) | unproven | no pair varies only it |
| JIT cache warmth | unproven | no cold-boot receipt |
| TP rank count | unproven | TP4 904 vs TP1 443 is model-confounded |
| chat-template staging | measured, cheap | llama.cpp: 0.24 s |
| image pull inside TTR | measured out | watchdog arms after container |

## 6. Unproven levers and their A/B designs

Each is one factory item, `track=support`, `stage=verifying`, whose
`spec.support.verification_boot` carries two `legs` that differ by one `overrides` entry.
The factory leases one host, boots both legs on it sequentially under one lease, and writes
one receipt per leg (`…/run-<id>/leg-<label>/`). No twin recipes.

| pair | arm | control | treated |
|---|---|---|---|
| L3 | qwen4-35b-…-solo-vllm | as shipped | `extra_args=--enforce-eager` |
| L4 | same | as shipped | `extra_args=--skip-server-warmup` |
| L5 | same | as shipped | `extra_args=--load-format fastsafetensors` |

**L2 (cold vs warm page cache) is not bootable from here.** The only cold-cache hook in the
registry, `mods/drop-caches/run.sh`, cannot drop anything, and its own README says so:
under sparkrun's rootless default `/proc/sys` is mounted read-only, and its command redirects
`3` into the log rather than into `drop_caches`. A cold leg therefore needs a host-level drop
by the operator between two boots of one arm — an ABBA out of band, not a factory pair.

Rules for every pair: same image digest, same host, one window with the fleet otherwise
idle, control before treated. A receipt is usable only with `boot_verdict=healthy`, a
non-null `ttr_s`, both legs on the same `hosts`, the same `image_digest`, and
`overrides_json` naming that leg's knob. A failed leg keeps its receipt, opens the item's
own gate, and is reported as failed; it is never retried by an agent.

Cost: 3 pairs, 6 boots, ~268 s each plus ~3 min factory overhead, ~0.5 node-hours of
occupied fleet. The repin A/B uses the same rig with `model_revision=<sha>` and
`--image <ref>@sha256:<new>` on the treated leg.

The TP1-vs-TP2 lever is deliberately unpaired: the two shapes need different node sets, so
co-tenancy would confound the delta.

### 2026-12-10 — T4 and T5 refused by the image, T5b substituted

The arm's pinned image is `vllm/vllm-openai@sha256:63a160da…` (vLLM
`0.1.dev26393+gf247de72b`). Its `vllm serve --help=all` (182,660 bytes) contains **no**
`--skip-server-warmup` — only `cudagraph_num_of_warmups` and the JIT-warmup config — and its
`--load-format` help documents `auto, pt, safetensors, instanttensor, ipc_cache, peer_cache,
npcache, dummy, tensorizer, runai_streamer, runai_streamer_sharded, sharded_state, mistral,
modelexpress`, with **no** `fastsafetensors`. T4 and T5 were therefore refused and no card was
created for either: a treated leg whose flag does not exist can only publish a failure.

T5b replaces T5 on operator approval, same arm and shape, treated leg
`extra_args=--load-format instanttensor`, card `item-151c0261ace7`. The help lists it:
`- "instanttensor" will load the Safetensors weights on CUDA devices using InstantTensor,
which enables distributed loading with pipelined prefetching and fast direct I/O.`

T5b is a **pre-change measurement of a loader the shipped arm will adopt if it wins** — faster
readiness with no health or quality regression lands `--load-format instanttensor` in
`recipes/qwen4/qwen4-35b-a3b-nvfp4-solo-vllm.yaml` itself, `{extra_args}` left empty. It is not
a variant arm, and a loss or failure is recorded here with the recipe unchanged.

### 2026-12-10 — first pair numbers, contaminated neighbours, dispatch frozen

Four legs, all healthy/clean, one host per pair. T3 (node-35): 277.6 s `rcpt-5a8786d212ba` ->
196.9 s `rcpt-17dc77309c34`, -80.7 s. T5b (node-30): 231.3 s `rcpt-e202f2395665` -> 98.3 s
`rcpt-bf2caa8d64c5`, -133.0 s, mechanism visible in the logs: `Loading weights took 148.50
seconds` (48 shards) against InstantTensor's `4.86GB/s` and `Loading weights took 25.15 seconds`.

Neighbours differed between legs: Ling's TP4 boot on 31-34 died at 04:40:08 (T3's control
finished 04:40:06) and a container-build boot ran on 31-34 from 04:40:52 through T3-treated,
T5b-control and T5b-treated, so the dominant load phase saw different shared-pool contention.

Both deltas sit inside the 324 s within-arm spread above, at n=1 per pair: unproven at this size,
not won, and eager trades graph and JIT warmup away. Dispatch was frozen; both legs released.

### 2026-12-10 — the eager delta is a page-cache artifact, InstantTensor holds

Both levers were re-measured with the fleet reserved. Four more legs, all healthy/clean,
node-30 under `pin_hosts`, 31-35 held idle except where the last row says otherwise:

| pair | card, host, fleet | control | treated | delta |
|---|---|---|---|---|
| T3 | `item-1b3af3707d4a`, node-35, unequal neighbours | 277.6 s `rcpt-5a8786d212ba` | 196.9 s `rcpt-17dc77309c34` | -80.7 s |
| T3 repeat | `item-1b3af3707d4a`, node-30, held fleet | 302.8 s `rcpt-d5cadbc722c2` | 220.5 s `rcpt-3696a13e7712` | -82.3 s |
| T5b | `item-151c0261ace7`, node-30, unequal neighbours | 231.3 s `rcpt-e202f2395665` | 98.3 s `rcpt-bf2caa8d64c5` | -133.0 s |
| T5br | `item-a2dabae39e07`, node-30, held fleet | 255.0 s `rcpt-5ee9f41a06ca` | 98.1 s `rcpt-dd3b0f8191a9` | -156.9 s |
| T3r | `item-da610cec1961`, node-30, warm control, MiMo TP2 on 31/32 | 220.1 s `rcpt-2e47df1ece3e` | 219.4 s `rcpt-f8945172d7ed` | -0.7 s |

**Eager is falsified as a flag effect.** Its three treated times, 196.9, 220.5 and 219.4 s, sit
at the warm-control level: every cold control runs 255.0-302.8 s, and T3r's control — the first
boot after T5br's pair on the same node — started warm and posted 220.1 s. Against that control
the treated leg measured **-0.7 s**. The ~-81 s the first two pairs showed is the leg-1-cold /
leg-2-warm page-cache asymmetry, worth 60-83 s (302.8 and 277.6 against 220.1), reproduced under
identical conditions by the same rig. `--enforce-eager` is not adopted.

**InstantTensor holds, and the cache confound is bounded below it.** Its treated times are 98.3
and 98.1 s — reproducible to 0.2 s across two pairs with different cache states — which is
**-122 s beyond the 220.1 s warm control** and -157 s below its own 255.0 s cold control, while
the entire cache effect is only 60-83 s. The mechanism is in the loader's own lines, not just
the total: `Loading weights took 148.50 seconds` (48 shards) against InstantTensor's `4.86GB/s`
and `Loading weights took 25.15 seconds`. The remaining caveat is order: the treated leg is
always leg 2, so a **mirrored treated-first pair** is the only clean close, and it is the next
measurement worth running.

T3r's contamination: the 31-35 reservation was released at 06:06:59Z by an external
operator-authorised action, and nine seconds later MiMo-V2.6-Flash-RL (`item-5fccc968600a`)
launched a TP2 boot on 31/32 that ran through both T3r legs. Its control was warm, so
co-tenancy cannot explain the eager null; it does mean T3r's absolute numbers are not a
quiet-fleet baseline.

The T3 repeat exists because the verifying stage re-ran `spec.support.verification_boot` on a
requeue: the paused pass re-booted the pair at 05:34Z and held node-30 for 16 minutes.
Per-leg receipts are now recorded and the boot is consumed after its pair (#238). The repeat is
used above because it did run on a reserved fleet, but it is an accident of that defect, not a
planned sample.
