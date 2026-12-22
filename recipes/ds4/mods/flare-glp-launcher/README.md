# `flare-glp-launcher`

Lane-local **staging mod** for serving DeepSeek-V4.1-Flash-1214 on 4x DGX Spark
(GB10, SM121) using the stock Hyperflare Rust runtime (`flare`) behind the Rust
model-alias proxy (`flare-glp-proxy`).

The runtime process model lives in the registry's `flare-glp` sparkrun plugin
(`plugins/flare_glp_runtime.py`). The plugin generates the structured Flare and
proxy argv, starts the rank-0 supervisor, and coordinates shutdown. This mod
only prepares the persistent container filesystem and optional API key:

- requires `/cache/runtime` to be sparkrun's runtime-cache bind mount;
- creates `/cache/runtime/flare/{cores,logs,run,trust,prefix-cache}`; the
  `flare-glp` plugin materializes a hardlinked real-directory core tree in the
  configured Hugging Face cache when `flare_glp.source` is configured and
  serves its `model.safetensors` directly, passing
  `--core-cache /cache/runtime/flare/cores` to every `flare run` unless the
  recipe overrides `core_cache`;
- generates `/cache/runtime/flare/run/api-key` (`0600`) when `FLARE_AUTH=1`;
- reowns the tree to the runtime-cache mount owner.

The `flare` image is built with the pinned Hyperflare source and
`flare-glp-proxy` (`recipes/ds4/Dockerfile.flare-dsv41-weightless`). See
[the Flare weightless runbook](https://github.com/littlecedar/hyperflare-inference/blob/main/docs/flare-dsv41-weightless.md) and
[the plugin install guide](../../FLARE-GLP-PLUGIN-INSTALL.md).

## Architecture

- **Stock Hyperflare runtime (`flare`):** Built from
  `littlecedar/hyperflare-inference@d1010f77395f66ada1de0c38daf23875c30b6568`
  (checkpoint source fix for shared filesystems and AOT selector-handle guard
  fix). The `flare-glp` plugin runs rank 0 on loopback (`127.0.0.1:18000`) with
  `--served-model-name deepseek-ai/DeepSeek-V4.1-Flash-1214`; ranks 1–3 join
  rank 0's TCP rendezvous (`rendezvous_port`, default `29800`) over switched
  ConnectX-7 RoCEv2 (`--roce-switch-only`).
- **Model-alias proxy (`flare-glp-proxy`):** Built in the same Rust 1.94.1 stage
  (`recipes/ds4/Dockerfile.flare-dsv41-weightless`). The plugin starts it beside
  rank-0 Flare on `0.0.0.0:8000`; before binding, it probes upstream
  `GET /v1/models` and fails closed if the loaded Flare core does not declare
  `steering_scale` or if `--steered-alpha` exceeds the core's declared range.
  Requests naming `deepseek-ai/DeepSeek-V4.1-Flash-1214` pass through unsteered
  (`steering_scale = 0.0`); requests naming
  `deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless` inject
  `"core_parameters": {"steering_scale": <alpha>}` via a top-level structural
  JSON splicer without altering strict tool-schema JSON or buffered prompt
  content. Helios isolates KV/latent prefix caches automatically by hashing
  `core_parameters` into `PrefixHistory`.
- **Supported HTTP and WebSocket surface:** `GET /v1/models`,
  `GET /v1/models/{*model}`, `GET /v1/model/info`, `GET /model/info`,
  `GET /api/tags`, `POST /api/show`, `POST /tokenize`,
  `POST /v1/messages/count_tokens`, `POST /v1/chat/completions`,
  `POST /v1/completions`, `POST /v1/responses`, `POST /v1/messages`, and
  stateful WebSocket `GET /v1/responses` (including `identity`, `gzip`,
  `deflate`, `br`, and `zstd` request bodies).

## Build, export, publish, and verify scripts (`recipes/ds4/`)

All cluster build and qualification scripts for this lane live in `recipes/ds4/`:

| Script / Dockerfile | Purpose |
|---|---|
| `Dockerfile.flare-dsv41-weightless` | Single Rust 1.94.1 stage compiling stock `flare` (`littlecedar/hyperflare-inference@d1010f77395f66ada1de0c38daf23875c30b6568`) and `flare-glp-proxy` for arm64 GB10. |
| `Dockerfile.flare-dsv41-weightless-prepare` | arm64 GB10 Ignition preparation and signing image (`ignition` + `littlecedar/hyperflare-recipes` GLP v3 + `flare` + `huggingface-hub`). Supports pinned Git refs (`RECIPES_REF`) or BuildKit `--build-context recipes_local=<dir>`. |
| `build-flare-dsv41-weightless-images.sh` | Builds serving and/or preparation images on an arm64 DGX Spark, verifies GLP v3 build gates, and pushes or streams images to peer hosts over SSH. |
| `export-flare-dsv41-weightless-core.sh` | Runs preflight on 4 Sparks, verifies `glp.dsv41-flash-1214-GLP-40-L1-30.gguf` (SHA-256 `8361f1d1...b633`) from the configured HF cache, seeds the shared `0600` `agent.token` and development trust files, runs concurrent 4-rank `ignition export` / `ignition join` (`sparkarena` GB10 TP=4 profile), verifies all 4 ranks with `flare inspect --json`, and optionally stages a local development core copy into `sparkrun`'s model-keyed host runtime cache (`~/.cache/sparkrun/runtime-cache/vllm/deepseek-ai__DeepSeek-V4.1-Flash-1214-76e92077/flare/{core,trust}`, legacy path; use `--no-stage` for published-source serving). |
| `publish-flare-dsv41-weightless-hf.sh` | Runs interactive `ignition keygen` (optional) and `ignition sign` on rank 0, writes root `publisher.json` and a model-card `README.md`, verifies all 4 ranks offline with `flare inspect`, pushes the core to Hugging Face via resumable `HfApi.upload_large_folder` (`HF_XET_HIGH_PERFORMANCE=1`), and optionally re-stages the signed core into the local runtime cache (`--stage-hosts`; legacy local-copy path, not published-source serving). |
| `verify-flare-dsv41-weightless.sh` | Zero-dependency Python 3 verifier testing `GET /v1/models`, `GET /v1/models/{model}`, `POST /tokenize`, non-streaming + SSE `POST /v1/chat/completions`, `POST /v1/responses` (including explicit `core_parameters.steering_scale` override), and RFC 6455 WebSocket `GET /v1/responses` on both model names. |
| `build-flare-dsv41-weightless.sh` | Top-level cluster runner chaining image build/distribution, 4-rank TP=4 export (with optional legacy local staging), and optional Hugging Face signing + upload. |

### Cluster run sequence (run on rank 0 GB10 Spark)

1. **Dry-run the full cluster plan** (replace `node0,node1,node2,node3` and `<HEAD_IP>` with your 4 Spark hosts and rank 0's reachable IPv4 address):

   ```bash
   ./recipes/ds4/build-flare-dsv41-weightless.sh \
     --hosts node0,node1,node2,node3 \
     --rendezvous-ip <HEAD_IP> \
     --recipes-ref <HYPERFLARE_RECIPES_SHA> \
     --hf-repo <ORG>/DeepSeek-V4.1-Flash-1214-Weightless-FLARE \
     --keygen --dry-run
   ```

   To build the preparation image directly from a local `hyperflare-recipes` checkout before pushing a commit, replace `--recipes-ref <SHA>` with `--recipes-dir /path/to/hyperflare-recipes`.

2. **Build images, export TP=4 GLP core, stage onto all 4 Sparks, and push signed core to Hugging Face:**
   Re-run the command above without `--dry-run` (or run `build-flare-dsv41-weightless-images.sh`, `export-flare-dsv41-weightless-core.sh`, and `publish-flare-dsv41-weightless-hf.sh` individually).

3. **Launch via `sparkrun` and run live endpoint verification:**

   ```bash
   sparkrun run recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml
   ./recipes/ds4/verify-flare-dsv41-weightless.sh --base-url http://<HEAD_IP>:8000
   ```

The defaults pin
`littlecedar/hyperflare-inference@d1010f77395f66ada1de0c38daf23875c30b6568`
for the shared-filesystem checkpoint source fix and the AOT selector-handle
guard fix. Both `build-flare-dsv41-weightless.sh`
and `build-flare-dsv41-weightless-images.sh` accept `--flare-repo URL` and
`--flare-ref REF`, and the top-level driver forwards them to the image builder.
Once the fix lands upstream, steer a build with
`--flare-repo https://github.com/NVIDIA/hyperflare-inference --flare-ref main`.

## Structured recipe defaults

The `flare-glp` runtime plugin consumes these recipe `defaults:` keys (the
weightless recipe sets them explicitly):

| Key | Default | Meaning |
|---|---|---|
| `package_path` | required without `flare_glp.source` | Explicit absolute core primary path for legacy direct-package recipes; recipes with `flare_glp.source` reject it and resolve the materialized core path from the configured HF cache |
| `deployment` | unset | Optional Flare deployment ID passed as `--deployment` to every rank |
| `tensor_parallel` | `1` | Total ranks; passed as `--tensor-parallel` to every rank, one Flare process per distinct host |
| `port` | `8000` | External proxy listen port |
| `host` | `0.0.0.0` | External proxy listen host |
| `internal_host` / `internal_port` | `127.0.0.1` / `18000` | Rank-0 Flare loopback listener behind the proxy |
| `rendezvous_port` | `29800` | Rank-0 TCP rendezvous port |
| `offline` / `prestaged` | `false` | Pass `--offline` / `--prestaged` to every rank |
| `roce_switch_only` | `false` | Pass `--roce-switch-only` for switched CX7 fabrics |
| `embedding_table_storage` / `embedding_table_cache_size` | unset / unset | Engram storage (`disk`, `ram`, or `hybrid`) and host RAM cache size (`hybrid` promotes complete `(layer, event)` tables in ascending layer order while they fit the budget) |
| `embedding_table_resident_scales` / `embedding_table_workers` | unset / unset | Pin Engram scales in host RAM and set the disk worker count (`1`, `2`, `4`, or `8`) |
| `no_advertise` | `true` with GLP | Keep rank-0 Flare out of discovery behind the proxy |
| `served_model_name` | required with GLP | Primary unsteered model name |
| `steered_model_name` | unset | Enables the GLP proxy; steered model alias |
| `steered_alpha` | `1.0` | Default `core_parameters.<steering_param>` injected for steered requests |
| `steering_param` | `steering_scale` | Helios `core_parameters` key |
| `allow_alpha_override` | `true` | Honor caller-supplied `core_parameters.<steering_param>` on steered requests |
| `max_body_bytes` | `134217728` | Proxy request body limit |
| `proxy_startup_timeout` | `180s` | Maximum wait for upstream `/v1/models` steering verification |
| `trust_store` / `publisher_keys` | unset | Flare trust files under the runtime cache (`/cache/runtime/flare/trust/`) |
| `api_key_file` | unset (or `/cache/runtime/flare/run/api-key` when `FLARE_AUTH=1`) | Shared 0600 key for Flare and the proxy |

Staging mod variables:

| Variable | Default | Meaning |
|---|---|---|
| `FLARE_ROOT` | `/cache/runtime/flare` | Persistent runtime-cache root under `/cache/runtime` |
| `FLARE_AUTH` | `0` | `1` generates the shared 0600 API key before serve |
| `FLARE_NODE_RANK` / `FLARE_NODE_HOST` | recipe template | Hook-only node metadata retained by the recipe |

## Qualification status

- **Implemented and verified on local Linux workstation:** Rust `flare-glp-proxy`
  unit and HTTP/SSE/compression/WebSocket parity tests pass under release build
  and `clippy -D warnings`; `hyperflare-recipes` GLP v3 loader and Triton
  HC-mean fold + companion `o_proj` CUDA parity tests pass on live CUDA.
- **Not yet run:** Full 4x DGX Spark `ignition export` / `ignition join`, arm64
  Docker image build, and live TP=4 multi-host serving with co-batched
  unsteered + steered requests.
