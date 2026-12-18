# `flare-glp-launcher`

Lane-local launcher mod for serving DeepSeek-V4.1-Flash-1214 on 4x DGX Spark
(GB10, SM121) using the stock Hyperflare Rust runtime (`flare`) behind the Rust
model-alias proxy (`flare-glp-proxy`).

## Architecture

- **Stock Hyperflare runtime (`flare`):** Built from
  `littlecedar/hyperflare-inference@d1010f77395f66ada1de0c38daf23875c30b6568`
  (checkpoint source fix for shared filesystems and AOT selector-handle guard
  fix). Rank 0 binds
  only loopback (`127.0.0.1:18000`) with `--served-model-name
  deepseek-ai/DeepSeek-V4.1-Flash-1214`; ranks 1–3 join rank 0's TCP rendezvous
  (`FLARE_RENDEZVOUS_PORT`, default `29800`) over switched ConnectX-7 RoCEv2
  (`--roce-switch-only`).
- **Model-alias proxy (`flare-glp-proxy`):** Built in the same Rust 1.94.1 stage
  (`recipes/ds4/Dockerfile.flare-dsv41-weightless`). Before binding `0.0.0.0:8000`,
  it probes upstream `GET /v1/models` and fails closed if the loaded Flare core
  does not declare `steering_scale` or if `--steered-alpha` exceeds the core's
  declared range. Requests naming `deepseek-ai/DeepSeek-V4.1-Flash-1214` pass
  through unsteered (`steering_scale = 0.0`); requests naming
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
| `export-flare-dsv41-weightless-core.sh` | Runs preflight on 4 Sparks, verifies `glp.dsv41-flash-1214-GLP-40-L1-30.gguf` (SHA-256 `8361f1d1...b633`) from the shared HF cache (`/mnt/beegfs/huggingface`), seeds the shared `0600` `agent.token` and development trust files, runs concurrent 4-rank `ignition export` / `ignition join` (`sparkarena` GB10 TP=4 profile), verifies all 4 ranks with `flare inspect --json`, and stages the core + trust files into `sparkrun`'s model-keyed host runtime cache (`~/.cache/sparkrun/runtime-cache/vllm/deepseek-ai__DeepSeek-V4.1-Flash-1214-76e92077/flare/{core,trust}`). |
| `publish-flare-dsv41-weightless-hf.sh` | Runs interactive `ignition keygen` (optional) and `ignition sign` on rank 0, writes root `publisher.json` and a model-card `README.md`, verifies all 4 ranks offline with `flare inspect`, pushes the core to Hugging Face via resumable `HfApi.upload_large_folder` (`HF_XET_HIGH_PERFORMANCE=1`), and optionally re-stages the signed core across all 4 Sparks. |
| `verify-flare-dsv41-weightless.sh` | Zero-dependency Python 3 verifier testing `GET /v1/models`, `GET /v1/models/{model}`, `POST /tokenize`, non-streaming + SSE `POST /v1/chat/completions`, `POST /v1/responses` (including explicit `core_parameters.steering_scale` override), and RFC 6455 WebSocket `GET /v1/responses` on both model names. |
| `build-flare-dsv41-weightless.sh` | Top-level cluster runner chaining image build/distribution, 4-rank TP=4 export/staging, and optional Hugging Face signing + upload. |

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
   sparkrun run recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml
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

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `FLARE_ROOT` | `/cache/runtime/flare` | Persistent runtime-cache root under `/cache/runtime` |
| `FLARE_CORE_PATH` | `${FLARE_ROOT}/core/model.safetensors` | Path to the exported TP=4 GLP Flare core primary file |
| `FLARE_WORLD_SIZE` | `4` | Total tensor-parallel ranks |
| `FLARE_RENDEZVOUS_HOST` | `SPARKRUN_HEAD_HOST` | Rank 0 rendezvous host (override if management and rail differ) |
| `FLARE_RENDEZVOUS_PORT` | `29800` | Rank 0 TCP rendezvous port |
| `FLARE_PRESTAGED` | `1` | Pass `--prestaged` when each rank holds its local core closure |
| `FLARE_ROCE_SWITCH_ONLY` | `1` | Pass `--roce-switch-only` for switched CX7 fabrics |
| `FLARE_EMBEDDING_STORAGE` | `disk` | Engram storage backend (`disk`, `ram`, `hybrid`) |
| `FLARE_EMBEDDING_CACHE_SIZE` | `1GiB` | Host RAM cache for disk-backed Engram rows |
| `FLARE_INTERNAL_PORT` | `18000` | Loopback port for Helios on rank 0 |
| `FLARE_STEER_PARAM` | `steering_scale` | Helios `core_parameters` key injected on steered requests |
| `FLARE_ALLOW_ALPHA_OVERRIDE` | `true` | Honor caller-supplied `core_parameters.steering_scale` on steered requests |
| `FLARE_AUTH` | `0` | `1` generates a 0600 API key shared by Helios and `flare-glp-proxy` |
| `FLARE_EXTRA_ARGS` | empty | Additional flags appended to `flare run` on every rank |

## Qualification status

- **Implemented and verified on local Linux workstation:** Rust `flare-glp-proxy`
  unit and HTTP/SSE/compression/WebSocket parity tests pass under release build
  and `clippy -D warnings`; `hyperflare-recipes` GLP v3 loader and Triton
  HC-mean fold + companion `o_proj` CUDA parity tests pass on live CUDA.
- **Not yet run:** Full 4x DGX Spark `ignition export` / `ignition join`, arm64
  Docker image build, and live TP=4 multi-host serving with co-batched
  unsteered + steered requests.
