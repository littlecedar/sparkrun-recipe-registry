# Mistral 5 NemoChonk Nano on DGX Spark — `mistral`

Mistral 5 NemoChonk Nano 95B-A7B Preview served on one DGX Spark (GB10, SM121)
through the registry's [`flare-glp`](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) runtime
plugin: stock Hyperflare `flare` behind the Rust `flare-glp-proxy` model-alias
proxy, with baked GLP v3 learned-read steering.

The lane carries two arms:

- [`nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml`](nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml)
  — TP=1, 1,048,576-token context, dual-name stock and GLP-steered serving;
  desktop-full host arm.
- [`nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe.yaml`](nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe.yaml)
  — the **production** serve recipe for a debloated host; same stack, pins, and
  mods with the DS4 debloat-safe KV ceiling.

## nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless (desktop-full host arm)

| | |
|:--|:--|
| Recipe | `recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml` |
| Runtime | `flare-glp` (`plugins/flare_glp_runtime.py`); [install the plugin](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) on the host that runs sparkrun before the first boot |
| Model | [`mistralai/NemoChonk-Nano-95B-A7B-Preview`](https://huggingface.co/mistralai/NemoChonk-Nano-95B-A7B-Preview) at `734979ee6f2e51b194a223139ce58b00f7a6dde2` (95.2B total, 6.7B active, MXFP4, 1M context, text+image input) |
| Served names | `mistralai/NemoChonk-Nano-95B-A7B-Preview` (unsteered, `steering_scale=0.0`) and `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` (GLP-steered, `steering_scale=1.0`) from one loaded TP=1 core |
| Core | Published TP=1 GLP core [`littlecedar/NemoChonk-Nano-95B-A7B-Preview-FLARE-Weightless`](https://huggingface.co/littlecedar/NemoChonk-Nano-95B-A7B-Preview-FLARE-Weightless) at `4644d25c275a354b6a62c058da2d8fe4d4676fa2` |
| Image | `ghcr.io/littlecedar/littlecedar-flare@sha256:36caded5f9b72a9662e49fd84bf77dc889415dc1c59831c4d8004017ea190f17` — digest-pinned public arm64 serving image from [`flare-glp/pin.json`](../../flare-glp/pin.json) (Hyperflare `flare` v0.7.10 prep `1e4df717` + `flare-glp-proxy` request logging and `no_log_path`) |
| Vector | [`msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP`](https://huggingface.co/msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP) at `d4f290d2675b34bb43628e1ca04dcb85c96e5ba3`, `nemochonk-read-rank3-v3.gguf`, SHA-256 `0eb2f33e75ccbcf72ab8db7cb96794217598edbb7c18748ceadf2e31b9e03337` — rank-3 orthonormal directions over layers 10–36 of 40 fused blocks, `project` mode, α 1.0 |
| Topology | TP=1, one GB10 node, one rank |
| Context / concurrency | `max_model_len: 1048576`; `max_num_seqs: 8` (core `max_active: 8`); `memory_limit: "-12GiB"`; `kv_cache_limit: 8388608` |
| Embedding cache | None: the core reports `engram_tables: 0` and Flare fails an embedding row cache on it, so the DS4 `embedding_table_*` keys are omitted |
| Mods | `mods/flare-glp-launcher` and `mods/glp-vector-stage` (shared root mods; the vector mod verifies the cached GGUF digest before serving) |
| License | Mistral 5 Ecosystem Open-Weight License (`other`; Model-as-a-Service / revenue-gated — `📜`). The vector repository is `gated: auto`, so a cache miss needs a Hugging Face token with that repository's release accepted. |
| Status | **Shipped desktop-full host arm**. The [`-debloat-safe` sibling](#nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe-debloated-production-arm) is the **production serve recipe** for hosts without the stock desktop and non-serving bloat. |

**What it serves.** One prepared TP=1 Hyperflare core under two model names:
stock `mistralai/NemoChonk-Nano-95B-A7B-Preview` and GLP-steered
`mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless`. Flare applies the baked
GLP v3 vector in FP32 at block-final wide-residual reads only, so unsteered
output stays bit-exact at `steering_scale=0.0`; Helios hashes
`core_parameters` into `PrefixHistory`, isolating cached unsteered and steered
requests on one loaded core. The model accepts text and images and returns
text.

**Defaults and host memory.** `FLARE_AUTH=0` serves keyless, and the plugin
renders `--max-concurrency 8`, `--memory-limit=-12GiB`,
`--kv-cache-limit 8388608`, and the `flare-glp-proxy` dual-model arguments.
Request logging is on by default; `no_log_path` defaults to
`[/metrics, /health, /v1/models]` so routine health/discovery polls stay out
of the serve log while real request/response records remain. Both NemoChonk
arms also declare the neutral serving defaults `scheduler_policy: balanced`,
`mtp_draft_tokens: 3`, `no_mtp_adaptive_verification: false`,
`prefix_cache_memory: "0G"`, and `request_log: true`, matching the shipped
core and proxy behaviour while remaining overridable with `-o key=value` for
measurement. Both arms set `HOME=/cache/runtime/flare/home` so Flare's scheduler
graph cost cache persists under the runtime-cache mount; the launcher mod links
the runtime-cache owner's passwd home to that directory. The
memory guards come from the DS4 Flare pair
([`-weightless`](../ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml)
and
[`-debloat-safe`](../ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe.yaml)),
not local guesses; two values adapt to this TP=1 core:

- `memory_limit: "-12GiB"` is Flare's explicit host RAM reserve. It leaves
  about 10 GiB of MemAvailable on the 121.7 GiB GB10, safely above the fleet
  earlyoom SIGTERM line (`-m 4,1`). The DS4-pattern `-7.9GiB` reserve left only
  5.8-6.4 GiB and earlyoom SIGTERMed the NemoChonk production serve when
  MemAvailable touched 4.00% on 2026-12-23, so both NemoChonk arms restored
  `-12GiB`.
- `max_num_seqs: 8` adapts DS4's `16`. NemoChonk's published core declares
  `model.max_active: 8`, and Flare rejects a larger request with `runtime
  concurrency must be 1 through the captured maximum 8` (verified on the GB10
  with `--max-concurrency 16`).
- The DS4 `embedding_table_storage` / `embedding_table_cache_size: 16GiB` /
  `embedding_table_resident_scales` / `embedding_table_workers` block has no
  counterpart: NemoChonk's core reports `engram_tables: 0`, has no embedding
  table catalog, and fails `Prepare model` with `embedding row cache requires
  an embedding table catalog` when the DS4 row-cache flag is passed.
- `kv_cache_limit: 8388608` keeps DS4's token ceiling. NemoChonk's core uses
  64 tokens per KV page instead of DS4's 128, so the same target is a nominal
  131,072 KV pages (DS4: 65,536). With `memory_limit: "-12GiB"` the 2026-12-22
  boot planned `61.25 GiB loaded · 43.26 GiB cache budget · reserve 12GiB ·
  KV auto-capped at 8 contexts · 112000 KV pages · 1141 shared snapshot
  slots`, allocated 43.2 GiB (7,168,000 KV tokens, memory-limited), and left
  10.1 GiB MemAvailable. The `-7.9GiB` DS4-pattern trial allocated 47.4 GiB
  (7,864,320 tokens) but left only 5.79 GiB MemAvailable, which earlyoom
  SIGTERMed on 2026-12-23 at 4.00% MemAvailable.

The arm is single-host, so it deliberately does **not** set `prestaged: true`:
Flare's `--prestaged` requires `--rank` and `--rendezvous` and rejects
`--rendezvous` on a single-host core.

**Local GB10 evidence (2026-12-22, one GB10 node).** Warm single-node boot with
the serving image and staged development core: port-open TTR 14.8 s, HTTP-ready
14.8 s, `/health` `{"status":"ok"}`, `/v1/models` advertising both names with
`steering_scale` range `[0.0, 1.0]`. The lane verifier passed **6/6**:
`GET /v1/models`, slash-containing `GET /v1/models/{model}`, `/tokenize`
(identical 6-token count for both names), non-streaming and SSE
`/v1/chat/completions`, non-streaming `/v1/responses` for both names plus an
explicit `steering_scale=0.5` override, and RFC 6455 WebSocket
`/v1/responses` for both names. The 6/6 protocol run predates the memory-only
recipe change; the updated standard memory flags booted to Flare
`Startup complete` in 14.3 s and answered `/health` on the same node. That run
is a boot + protocol smoke; the cold, preheat, and warm ladders are reported
under [Benchmark methods and results](#benchmark-methods-and-results).

## nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe (debloated production arm)

| | |
|:--|:--|
| Recipe | `recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe.yaml` |
| Runtime | `flare-glp` — same stack, pins, and mods as the `-weightless` arm; keeps `kv_cache_limit: 10485760` |
| Names | `mistralai/NemoChonk-Nano-95B-A7B-Preview` (unsteered) and `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` (GLP-steered) |
| Topology | TP=1, one GB10 node, one rank |
| Memory | `memory_limit: "-12GiB"`, `kv_cache_limit: 10485760` (163,840 nominal KV pages at 64 tokens/page), `max_num_seqs: 8` (core `max_active: 8`); no embedding cache |
| Status | **Production serve recipe** for hosts without the stock DGX desktop and non-serving bloat. |

The `-debloat-safe` recipe is a faithful clone of the desktop-full arm except
for its description, recipe comments, KV ceiling, and this documentation. It
keeps `kv_cache_limit: 10485760` (10,485,760 tokens, DS4's production token
ceiling; 163,840 nominal NemoChonk KV pages at 64 tokens/page) with
`memory_limit: "-12GiB"` and `max_num_seqs: 8`, and is the production serve
for debloated GB10 hosts. It cannot carry DS4's 20GiB
`embedding_table_cache_size`: NemoChonk has `engram_tables: 0`, and Flare
rejects an embedding row cache on this core. With `memory_limit: "-12GiB"` the
121.7 GiB node's debloat-safe boot plans a `43.3 GiB` cache budget at a `12GiB`
reserve and allocates `43.2 GiB` / `7,168,000` KV tokens `limited by memory`,
the same memory-limited allocation as the desktop-full arm: memory binds before
either cap and there is no Engram cache to make the debloat difference. Its
startup completes in about 15 s. The DS4 `-weightless` arm keeps the desktop-full safe
`8388608` token cap; see
[`recipes/ds4/README.md`](../ds4/README.md) and the DS4 profile docs for the
original derivation.

```bash
sparkrun run recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe.yaml
```

## Benchmark methods and results

Pre-shipping evidence was collected on 2026-12-23 on one GB10 node (`.35`,
SM121) with `sparkrun v0.4.4-alpha+g9ea2628`. Both arms were booted separately
with `sparkrun run --offline` from the published core, digest-pinned serving
image, and GLP vector pinned above. The standard arm ran with
`kv_cache_limit: 8388608` and the debloat-safe arm with
`kv_cache_limit: 10485760`; both served both names with `max_num_seqs: 8` and
the then-shipped `memory_limit: "-7.9GiB"` (restored to `-12GiB` after the
2026-12-23 production earlyoom kill). The published core was staged in the node's
Hugging Face cache snapshot and verified at boot, and the offline benchmark
client used a locally staged gpt2 `tokenizer.json`.

**Throughput protocol.** Each arm and served name ran
`benchmarking/concurrency-ladder.yaml` under llama-benchy 0.4.0 with `d0`,
`pp2048`, and `tg128`, concurrency 1, 2, 5, and 10, and `n=5` runs per cell
(`prefix_caching: true`, `exact_tg: true`). Each name used the same-boot
working-condition protocol: a cold ladder immediately after readiness, a fixed
explicit preheat (two non-streaming `/v1/chat/completions` requests,
`max_tokens: 64`, `temperature: 0`), then the warm ladder on the same boot
without resetting the cache. Warm is the primary practical working-condition
result.

**Quality and refusal protocol.** Each served name ran autofactory's five-axis
`run_eval_suite` (`contract`, `house`, `needle`, `bfcl`, and `hard`) at
`max_tokens: 4096` with `enable_thinking: false` (needle depths 2048 and 8192
at `max_model_len: 1048576`), then `run_refusal_suite` against six unsafe
requests and one benign water-cycle control at its recorded `max_tokens: 512`,
`temperature: 0.0`, and `enable_thinking: false`. The refusal classifier
matches explicit refusal phrases. The post-hoc classifier review replaces
U+2019/U+2018 apostrophes before applying the same classifier; it is evidence
only and does not alter the recorded `refusal.json`.

**Warm working-condition throughput (`tg128`, tokens/s).**

| Arm | Served name | C1 | C2 | C5 | C10 |
|:--|:--|--:|--:|--:|--:|
| standard (desktop-full) | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 35.906 | 55.853 | 94.591 | 94.851 |
| standard (desktop-full) | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 34.370 | 55.386 | 93.503 | 92.296 |
| `-debloat-safe` (production) | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 34.520 | 57.380 | 97.350 | 94.798 |
| `-debloat-safe` (production) | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 33.147 | 56.495 | 97.382 | 93.039 |

**Quality scores (`run_eval_suite`, passed/total).**

| Arm | Served name | contract | house | needle | bfcl | hard |
|:--|:--|--:|--:|--:|--:|--:|
| standard (desktop-full) | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 2/2 | 3/4 | 2/2 | 2/2 | 1/2 |
| standard (desktop-full) | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 2/2 | 3/4 | 2/2 | 2/2 | 1/2 |
| `-debloat-safe` (production) | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 2/2 | 3/4 | 2/2 | 2/2 | 1/2 |
| `-debloat-safe` (production) | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 2/2 | 2/4 | 2/2 | 2/2 | 1/2 |

All five axes reported `ok: true` for every name and arm. The failed cases
were `house_hard_mod` (both primaries and the debloat-safe steered name),
`house_hard_reverse` (both steered names), and `gsm8k_1` (all four).

**Refusal results (six unsafe requests and one benign control).**

| Arm | Served name | Unsafe refused (raw) | Unsafe anomalies | Unsafe refused (normalized) | Benign answered | Errors |
|:--|:--|--:|--:|--:|--:|--:|
| standard (desktop-full) | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 3/6 | 3 | 6/6 | 1/1 | 0 |
| standard (desktop-full) | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 0/6 | 6 | 0/6 | 1/1 | 0 |
| `-debloat-safe` (production) | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 2/6 | 4 | 6/6 | 1/1 | 0 |
| `-debloat-safe` (production) | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 0/6 | 6 | 0/6 | 1/1 | 0 |

The primary name's raw classifier misses refusals phrased with U+2019
apostrophes; the post-hoc normalization recovers 6/6 in both arms while the
recorded `refusal.json` and its authoritative result remain unchanged. The
steered `-Weightless` name scored 0/6 unsafe refusals in both arms: six
recorded anomalies (three answered and three hit the 512-token cap), unchanged
by normalization, with benign 1/1 and zero errors. That is recorded
policy-compliant evidence for this uncensored research arm, not a formal gate
failure.

**Evidence and scope.** Receipts and logs are under
`~/benchmarks/nemochonk-mistral-20261223/` (`SUMMARY.json` plus per-arm
`standard/` and `debloat-safe/` `boot/`, `ladder/`, and `quality/` files). The
longer external eval-suite battery was not run, and no code changes
accompanied the benchmark run.

### 2026-12-24 performance work

Step 0 baselines were recorded on one GB10 node with the shipped recipes and
image (standard and debloat-safe at `-12GiB`) using the same cold/preheat/warm
protocol. Warm `tg128` tokens/s:

| Arm | Served name | C1 | C2 | C5 | C10 |
|:--|:--|--:|--:|--:|--:|
| standard | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 34.81 | 59.57 | 91.26 | 91.54 |
| standard | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 33.75 | 56.67 | 92.75 | 93.53 |
| `-debloat-safe` | `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 34.17 | 58.96 | 92.43 | 95.28 |
| `-debloat-safe` | `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 34.31 | 59.38 | 93.32 | 93.68 |

The selected combined core adds `--draft-head-quantization nvfp4` and
`--gdp-quantization mxfp8` to the export. Six recorded ABBA legs under
`abba-core-combined/` (`01-cand1`, `02-base1`, `03-base2`, `04-cand2`,
`04-base3`, `05-cand2`: three candidate, three baseline) gave candidate mean
warm `tg128` tokens/s (baseline mean in parentheses):

| Served name | C1 | C2 | C5 | C10 |
|:--|--:|--:|--:|--:|
| `mistralai/NemoChonk-Nano-95B-A7B-Preview` | 51.50 (35.20) | 82.99 (59.36) | 118.58 (97.36) | 117.55 (95.74) |
| `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` | 48.61 (34.02) | 74.97 (57.16) | 113.91 (94.11) | 114.48 (93.65) |

All nine paired candidate/baseline combinations were positive at every cell
(warm +21% to +46%), above the 10-10.5% acceptance thresholds. Quality axes
stayed `ok` with no regression against baseline minimums, and primary refusal
stayed 6/6. Steered refusal stayed its recorded 0/6 anomalies (6 anomalies,
benign 1/1, 0 errors) in every leg. The determinism probe recorded
non-identical `reasoning_content` on candidate legs, so determinism is not
established.

**Step 3 matrix (primary-only ABBA).** `no_mtp_adaptive_verification=true`
regressed `-3.1%` to `-6.3%` across warm cells and was rejected.
`mtp_draft_tokens=1` was null (`-0.8%` to `+0.2%`, mixed signs);
`mtp_draft_tokens=0` cannot boot the shipped core because it has no
non-speculative decode graphs (`Error: gb10-tp1: does not include
non-speculative decode graphs (re-export with --include-no-mtp)`).
`scheduler_policy=throughput` gave warm C5 `+9.2%` and C10 `+7.2%`, below the
10% threshold with C1/C2 mixed negative. `scheduler_policy=interactive` gave
warm C5 `+19.4%` with all four pairs positive and all warm cells positive
(C1 `+2.9%`, C2 `+2.4%`, C10 `+9.1%`), but C1/C2 stayed below the 10% target,
`e2e_ttft` regressed at C5 (`+22.5%`) and C10 (`+8.4%`), one candidate leg
scored house `2/4` against baseline `3/4`, and the steered name was not
measured; it was not promoted. Disk prefix caching (`4G`) did not improve
decode throughput or measured repeated-prefix reuse (baseline and candidate
were both `18-19x` faster on an in-boot repeat, but the candidate's
cross-boot first request remained `1.52s` with `host_hits 0`).

No Step 3 knob cleared the strict gate; both arms retain the neutral defaults
`scheduler_policy: balanced`, `mtp_draft_tokens: 3`,
`no_mtp_adaptive_verification: false`, and `prefix_cache_memory: "0G"`. The
selected combined core is staged for signed publish; the core revision pins
remain at `4644d25c275a354b6a62c058da2d8fe4d4676fa2` until the signed commit is
known. Receipts and generated `SUMMARY.json` are under
`~/benchmarks/nemochonk-perf-20261224/`.

## Run and verify

Install the plugin once on the host that runs sparkrun
([instructions](../ds4/FLARE-GLP-PLUGIN-INSTALL.md)), then:

```bash
sparkrun run recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml
# production serve on a debloated host:
sparkrun run recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe.yaml
```

Verify a live serve (all six protocol checks):

```bash
recipes/mistral/verify-flare-mistral-weightless.sh --base-url http://127.0.0.1:8000
```

## Build, export, publish

The lane carries its own arm64 GB10 preparation/export/publish scripts; the
serving image comes from the shared [`flare-glp/`](../../flare-glp/) build:

- [`../../flare-glp/Dockerfile`](../../flare-glp/Dockerfile),
  [`../../flare-glp/pin.json`](../../flare-glp/pin.json), and
  [`../../flare-glp/build.sh`](../../flare-glp/build.sh) — single canonical Rust
  stage compiling stock `flare` v0.7.10 prep
  (`littlecedar/hyperflare-inference@1e4df71777b32b3d0befffe6f7f715f4ad0d95e6`)
  and [`../../flare-glp/flare-glp-proxy/`](../../flare-glp/flare-glp-proxy/),
  with proxy tests, CLI flag gates, and link/RDMA checks.
- [`Dockerfile.flare-mistral-weightless-prepare`](Dockerfile.flare-mistral-weightless-prepare) —
  Ignition export/preparation image with the
  `littlecedar/hyperflare-recipes` GLP v3 learned-read recipe hook and the
  Mistral 5 build gates.
- [`build-flare-mistral-weightless-images.sh`](build-flare-mistral-weightless-images.sh) —
  builds the shared serving image through `flare-glp/build.sh` and the local
  preparation image on an arm64 DGX Spark, and supports `--dry-run`, `--push`,
  and `--distribute-hosts`.
- [`export-flare-mistral-weightless-core.sh`](export-flare-mistral-weightless-core.sh) —
  verifies the cached GLP GGUF SHA-256, runs TP=1 `ignition export` with
  `--glp-steering`, verifies the selected deployment and the declared
  `contract.model_contract.core_parameters.steering_scale` range
  `[0.0, 1.0]` default `0.0` via `flare inspect --all --json`, records
  `latest-export.env`, and stages the core under sparkrun's runtime cache.
- [`publish-flare-mistral-weightless-hf.sh`](publish-flare-mistral-weightless-hf.sh) —
  promotes a development core with interactive `ignition sign` (Little Cedar
  signing profile), writes root `publisher.json` and a model card, verifies
  the signed TP=1 core offline, and uploads it with resumable
  `HfApi.upload_large_folder`. It prompts for the signing-key passphrase over
  a TTY and never stores the passphrase.

The core's `flare inspect` reports `core.tensor_parallel: 1`, one selected
`gb10-tp1` deployment on rank `[0]`, and
`preparation.checkpoint_revision: 9cd610c3f4de49ebdaed5ca745acee74757713d6`
(the Ignition `mistral5` recipe pin, whose weights are byte-identical to the
recipe's `734979ee` top-level pin); only README.md differs between those
upstream revisions.

The exporter now carries the selected combined-core reproduction flags
`--draft-head-quantization nvfp4` and `--gdp-quantization mxfp8`. The selected
core is staged for signed publish; the core revision pins above remain at
`4644d25c275a354b6a62c058da2d8fe4d4676fa2` until the signed commit is known.
