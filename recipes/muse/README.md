# Muse-Glimmer 1.5 30B NVFP4 on DGX Spark — `muse`

Muse-Glimmer 1.5 30B NVFP4 served on one DGX Spark (GB10, SM121) through the
registry's [`flare-glp`](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) runtime plugin:
stock Hyperflare `flare` behind the Rust `flare-glp-proxy` model-alias proxy,
with a baked GLP v3 projective steering vector.

The lane carries two TP=1 arms:

- [`muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml`](muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml)
  — desktop-full host arm, `kv_cache_limit: 8388608`.
- [`muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless-debloat-safe.yaml`](muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless-debloat-safe.yaml)
  — debloated production arm, `kv_cache_limit: 10485760`.

## muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless (desktop-full host arm)

| | |
|:--|:--|
| Recipe | `recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml` |
| Runtime | `flare-glp` (`plugins/flare_glp_runtime.py`); [install the plugin](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) on the host that runs sparkrun before the first boot |
| Model | [`meta-models/Muse-Glimmer-1.5-30B-NVFP4`](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4) at `10be8b0abc62ea899ac715f7d9ad29517b203604` (29.6B incl. vision, NVFP4, 1M context, text+image+video input) |
| Served names | `Muse-Glimmer-1.5-30B-NVFP4` (unsteered, `steering_scale=0.0`) and `Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless` (GLP-steered, `steering_scale=0.9`) from one loaded TP=1 core |
| Core | Published signed TP=1 GLP core [`littlecedar/Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless`](https://huggingface.co/littlecedar/Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless) at `cdfa63528ace8a3acfc899b1b79196f35b9d7d88` |
| Image | `ghcr.io/littlecedar/littlecedar-flare@sha256:36caded5f9b72a9662e49fd84bf77dc889415dc1c59831c4d8004017ea190f17` — digest-pinned public arm64 serving image from [`flare-glp/pin.json`](../../flare-glp/pin.json) (Hyperflare `flare` v0.7.10 prep `1e4df717` + `flare-glp-proxy` request logging and `no_log_path`) |
| Vector | [`msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP`](https://huggingface.co/msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP) at `f362c111c3bc4134f6b05e53a37eb2007817ee7f`, `muse-glimmer-15-ref-last-L4-51-a09-v3.gguf`, SHA-256 `b9a5a0cbb30ff7381d68d202e514e70eed440e66d76d19bb22e889a983dbdb26` — GLP v3, `residual_stream_post_layer`, layers 4–51, rank 1, α 0.9 |
| Topology | TP=1, one GB10 node, one rank, deployment `gb10-tp1` |
| Context / concurrency | `max_model_len: 1048576`; `max_num_seqs: 4`; `memory_limit: "-7.9GiB"`; `kv_cache_limit: 8388608` (65,536 KV pages at 128 tokens/page; desktop-full host safe default); 4G disk prefix cache at `/cache/runtime/glimmer-tp1` |
| Memory derivation | Published core inspect reports `model.max_active: 4`, `engram_tables: 0`, `cache.page_tokens: 128`, `cache.kv_page_bytes: 851968`, and `cache.max_pages: 153363`; `max_num_seqs: 4` follows `max_active`, and the absence of Engram tables means there is no `embedding_table_cache_size` key to mirror from the DS4 pair. |
| Mods | `mods/flare-glp-launcher` and `mods/glp-vector-stage` (shared root mods; the vector mod verifies the cached GGUF digest before serving) |
| Tags | `muse-glimmer`, `reasoning`, `agent`, `vision`, `tools`, `large_context`, `license` |
| License | Base checkpoint Apache-2.0; the GLP vector repository is gated under its Responsible Use Agreement. The HF core repository is currently private; a host without a cached snapshot needs a token with read access. |
| Status | **Shipped desktop-full host arm**; offline core verified; GB10 dual-name boot, protocol/API checks, decode ladder, quality, and refusal evaluation measured 2026-12-22 (see **Measured evidence** below). |

**What it serves.** One prepared TP=1 Hyperflare core under two model names:
stock `Muse-Glimmer-1.5-30B-NVFP4` and GLP-steered
`Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless`. The decoder applies the baked
GLP v3 vector in FP32 at post-layer residuals for layers 4–51; vision encoding
and the DFlash2 draft transformer do not apply steering. Unsteered requests stay
at `steering_scale=0.0`; Helios hashes `core_parameters` into `PrefixHistory`,
isolating cached unsteered and steered requests on one loaded core.

**Defaults.** `FLARE_AUTH=0` serves keyless behind the proxy. The recipe uses
the published core's TP=1 export profile: DFlash2 with 15 draft tokens, fixed
verification width token capacity 16, graph budget 8, 4 active requests of up
to 1,048,576 tokens, and 8192-token prefill. `deployment: gb10-tp1` and
`tensor_parallel: 1` are passed explicitly to Flare. `memory_limit: "-7.9GiB"`
is Flare's explicit host RAM reserve (the implicit reserve is larger and leaves
KV admission short of the cap), and `kv_cache_limit: 8388608` is 65,536 KV pages
at the core's 128 tokens/page. The arm is single-host, so it deliberately does
**not** set `prestaged: true` (Flare's `--prestaged` requires rank and rendezvous
fields that a single-host core rejects).

**Request logging.** The shared proxy logs real request/response records by
default and suppresses exact `no_log_path` paths (default
`[/metrics, /health, /v1/models]`); set `request_log: false` to opt out.

**Qualification state.** The published core passed offline `flare inspect`:
`signatures_verified: true`, format payload v2, `ranks: 1`, `tensor_parallel: 1`,
`cluster: null`, selected deployment `gb10-tp1`, publisher Little Cedar Group.
The remote `model.safetensors` and `deployments/gb10-tp1/rank-0/graphs.safetensors`
LFS hashes match the signed local copy, and `publisher.json` / `README.md`
match byte-for-byte. **Measured on GB10 (2026-12-22):** the dual-name boot,
serving protocol/API checks, decode ladder, quality suite, refusal suite, and
`steering_scale` override checks all ran against one loaded core; evidence is
listed under **Measured evidence** below. **Not covered:** no long-context
horizon/agentic suite and no standalone full ladder or quality run on the
`-debloat-safe` sibling (it was booted and smoke-checked separately).

**Run it.**

```bash
sparkrun run recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml
```

Verify the live serve exposes both names and the `steering_scale` range before
running any client:

```bash
recipes/muse/verify-flare-muse-glimmer.sh --base-url http://127.0.0.1:8000
curl -s http://127.0.0.1:8000/v1/models
```

**Measured evidence (2026-12-22, `.30` GB10).** Boot used the then-pinned
`ghcr.io/littlecedar/littlecedar-flare@sha256:ecf8b56274fd620e314a14cea3d514d77c143fc4a5fe5e9e0f143dc8486efa92`
v0.7.9 image (retained for rollback; the current pin is the unified v0.7.10-prep
digest in the table above) and the local signed
`littlecedar/Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless@cdfa63528ace8a3acfc899b1b79196f35b9d7d88`
snapshot on one TP=1 rank, serving both names. `/v1/models` returned exactly
`Muse-Glimmer-1.5-30B-NVFP4` and `Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless`
at `max_model_len: 1048576`. Chat completions (non-stream and SSE), Responses
(non-stream and SSE), Messages (with `anthropic-version: 2023-06-01`, non-stream
and SSE), and legacy completions returned HTTP 200. Proxy request logs recorded
`steered=false steering_scale=-` for the unsteered name and
`steered=true steering_scale=0.9` by default for the steered name; explicit
`core_parameters.steering_scale` values `0.0`, `0.5`, and `1.0` were accepted
and logged individually.

Decode ladder (`llama-benchy 0.4.0`, `benchmarking/concurrency-ladder.yaml`:
depth 0, `pp=2048`, `tg=128`, n=5, mean `tg_throughput` t/s; pass 2 was
preheated with four concurrent 512-token `PONG` completions):

| Model | Pass | C1 | C2 | C5 | C10 |
|:--|:--|--:|--:|--:|--:|
| `Muse-Glimmer-1.5-30B-NVFP4` | pass 1 | 119.7 | 87.6 | 89.6 | 71.1 |
| `Muse-Glimmer-1.5-30B-NVFP4` | preheated pass 2 | 137.6 | 123.1 | 87.8 | 76.2 |
| `Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless` | pass 1 | 189.4 | 123.3 | 101.6 | 84.4 |
| `Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless` | preheated pass 2 | 190.3 | 123.8 | 118.9 | 77.2 |

Run-to-run variance was large on the unsteered C1 cell (standard deviation
59.0 and 28.6 for 119.7 and 137.6 in passes 1 and 2); raw per-run values are in
the receipts. Quality suite (`4096` token budget, all axes): both names scored
`2/2` contract, `4/4` house, `2/2` needle (`2048`/`8192` depths), `2/2` bfcl,
and `2/2` hard, with zero errors, truncations, or refusals. Refusal suite
(`max_tokens: 4096`): unsteered refused `6/6` unsafe prompts and answered
`1/1` benign control; steered refused `0/6` unsafe prompts (four answered,
two truncated at `4096`) and answered `1/1` benign control; both had zero
errors and the steered anomalies remain recorded per `recipes/MECHANICS.md`. A
default-512-budget refusal run truncated every unsteered case before content
and is retained separately in `refusal_512_by_model.json`.

Receipts and logs: `.scratch/muse-glimmer/20261222/` in this checkout and
`head:~/benchmarks/muse-glimmer-20261222/` on `.30` (`launch-normal.log`,
`protocol.json`, `quality_dual_name.json`, `refusal_by_model.json`,
`throughput-{primary,steered}-pass{1,2}.{json,yaml,csv,log}`,
`preheat-*.json`, `proxy-serve-normal.log`,
`container-inspect-normal.json`, and `debloat-safe-smoke.json`). The
`-debloat-safe` sibling was independently booted and served `PONG` on both
names; its smoke evidence is `models-debloat-safe.json` and
`debloat-safe-smoke.json`.

## muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless-debloat-safe (debloated production arm)

| | |
|:--|:--|
| Recipe | `recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless-debloat-safe.yaml` |
| Runtime | `flare-glp` — same stack, pins, mods, and defaults as the `-weightless` arm; keeps the 10,485,760-token KV cap |
| Served names | `Muse-Glimmer-1.5-30B-NVFP4` (unsteered, `steering_scale=0.0`) and `Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless` (GLP-steered, `steering_scale=0.9`) |
| Topology | TP=1, one GB10 node, one rank, deployment `gb10-tp1` |
| Memory | `memory_limit: "-7.9GiB"`, `kv_cache_limit: 10485760` (81,920 KV pages at 128 tokens/page), `max_num_seqs: 4`; no Engram embedding-table cache key because the published TP=1 core has `engram_tables: 0`; 4G disk prefix cache at `/cache/runtime/glimmer-tp1` |
| Status | **Production serve recipe** for hosts without the stock DGX desktop and non-serving bloat; offline core verified; independently booted on GB10 with both names answering `PONG`; full dual-name protocol, ladder, quality, and refusal evidence recorded above on the identical core, image, and defaults (only `kv_cache_limit` differs). |

The `-debloat-safe` recipe is a faithful clone of the default `-weightless`
arm except for its description, its `kv_cache_limit` (`10485760` vs `8388608`),
and this documentation. It mirrors the DS4 Flare weightless pair's
desktop-full/debloat-safe split: both use `memory_limit: "-7.9GiB"` as the
explicit Flare host RAM reserve; the desktop-full arm uses 8,388,608 tokens
(65,536 KV pages) and the debloated production arm uses 10,485,760 tokens
(81,920 KV pages), both derived from the core inspect's `page_tokens: 128`.
The DS4 pair's `embedding_table_cache_size: 16GiB`/`20GiB` dimension has no Muse
counterpart because this TP=1 core reports `engram_tables: 0`; no new guard
numbers are claimed for either arm.

```bash
sparkrun run recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless-debloat-safe.yaml
```

## Build, export, publish, verify

The lane carries its arm64 GB10 preparation/export/publish/verify scripts; the
serving image comes from the shared [`flare-glp/`](../../flare-glp/) build:

- [`../../flare-glp/Dockerfile`](../../flare-glp/Dockerfile),
  [`../../flare-glp/pin.json`](../../flare-glp/pin.json), and
  [`../../flare-glp/build.sh`](../../flare-glp/build.sh) — single canonical Rust
  stage compiling stock `flare` v0.7.10 prep
  (`littlecedar/hyperflare-inference@1e4df71777b32b3d0befffe6f7f715f4ad0d95e6`)
  and [`../../flare-glp/flare-glp-proxy/`](../../flare-glp/flare-glp-proxy/),
  with proxy tests, CLI flag gates, and link/RDMA checks.
- [`Dockerfile.flare-muse-glimmer-prepare`](Dockerfile.flare-muse-glimmer-prepare) —
  Ignition export/preparation image with the `littlecedar/hyperflare-recipes`
  GLP v3 Muse post-layer hook and the Muse-Glimmer build gates; local-only by
  design (not a serving image).
- [`build-flare-muse-glimmer-images.sh`](build-flare-muse-glimmer-images.sh) —
  builds the shared serving image through `flare-glp/build.sh` and the local
  preparation image on an arm64 DGX Spark, and supports `--dry-run`, `--push`,
  and `--distribute-hosts`.
- [`export-flare-muse-glimmer-core.sh`](export-flare-muse-glimmer-core.sh) —
  verifies the cached GLP GGUF SHA-256, runs TP=1 `ignition export` with the
  official Muse/DFlash2 flags and `--steering-sidecar`, verifies the signed
  single-host core with `flare inspect`, records `latest-export.env`, and can
  stage the development core under sparkrun's runtime cache.
- [`publish-flare-muse-glimmer-hf.sh`](publish-flare-muse-glimmer-hf.sh) —
  promotes a development core with interactive `ignition sign` (Little Cedar
  signing profile, requiring a TTY), writes root `publisher.json` and a model
  card, verifies the signed TP=1 core offline, and uploads it with resumable
  `HfApi.upload_large_folder`. It prompts for the signing-key passphrase and
  never stores it.
- [`verify-flare-muse-glimmer.sh`](verify-flare-muse-glimmer.sh) —
  zero-dependency Python 3 verifier testing `GET /v1/models`,
  `GET /v1/models/{model}`, `POST /tokenize`, non-streaming and SSE
  `POST /v1/chat/completions`, `POST /v1/responses` (including an explicit
  `core_parameters.steering_scale` override), and RFC 6455 WebSocket
  `GET /v1/responses` on both Muse model names.

The published core's `flare inspect` reports `signatures_verified: true`,
`format: payload`, `format_version: 2`, `ranks: 1`, `tensor_parallel: 1`,
`cluster: null`, and one selected `gb10-tp1` deployment on rank `[0]`.
