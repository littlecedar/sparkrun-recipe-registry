# Muse-Glimmer 1.5 30B NVFP4 on DGX Spark — `muse`

Muse-Glimmer 1.5 30B NVFP4 served on one DGX Spark (GB10, SM121) through the
registry's [`flare-glp`](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) runtime plugin:
stock Hyperflare `flare` behind the Rust `flare-glp-proxy` model-alias proxy,
with a baked GLP v3 projective steering vector.

The lane carries one arm:

- [`muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml`](muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml)
  — TP=1, 1,048,576-token context, dual-name stock and GLP-steered serving.

## Arm

| | |
|:--|:--|
| Recipe | `recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml` |
| Runtime | `flare-glp` (`plugins/flare_glp_runtime.py`); [install the plugin](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) on the host that runs sparkrun before the first boot |
| Model | [`meta-models/Muse-Glimmer-1.5-30B-NVFP4`](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4) at `10be8b0abc62ea899ac715f7d9ad29517b203604` (29.6B incl. vision, NVFP4, 1M context, text+image+video input) |
| Served names | `Muse-Glimmer-1.5-30B-NVFP4` (unsteered, `steering_scale=0.0`) and `Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless` (GLP-steered, `steering_scale=0.9`) from one loaded TP=1 core |
| Core | Published signed TP=1 GLP core [`littlecedar/Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless`](https://huggingface.co/littlecedar/Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless) at `cdfa63528ace8a3acfc899b1b79196f35b9d7d88` |
| Image | `ghcr.io/littlecedar/littlecedar-flare@sha256:ecf8b56274fd620e314a14cea3d514d77c143fc4a5fe5e9e0f143dc8486efa92` — digest-pinned public arm64 serving image (Hyperflare `flare` v0.7.9 `1eb3ad45` + `flare-glp-proxy`) |
| Vector | [`msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP`](https://huggingface.co/msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP) at `f362c111c3bc4134f6b05e53a37eb2007817ee7f`, `muse-glimmer-15-ref-last-L4-51-a09-v3.gguf`, SHA-256 `b9a5a0cbb30ff7381d68d202e514e70eed440e66d76d19bb22e889a983dbdb26` — GLP v3, `residual_stream_post_layer`, layers 4–51, rank 1, α 0.9 |
| Topology | TP=1, one GB10 node, one rank, deployment `gb10-tp1` |
| Context / concurrency | `max_model_len: 1048576`; `max_num_seqs: 4`; `memory_limit: "96G"`; `kv_cache_limit: 4194304`; 4G disk prefix cache at `/cache/runtime/glimmer-tp1` |
| Mods | `mods/flare-glp-launcher` and `mods/glp-vector-stage` (shared root mods; the vector mod verifies the cached GGUF digest before serving) |
| License | Base checkpoint Apache-2.0; the GLP vector repository is gated under its Responsible Use Agreement. The HF core repository is currently private; a host without a cached snapshot needs a token with read access. |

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
`tensor_parallel: 1` are passed explicitly to Flare. The arm is single-host, so
it deliberately does **not** set `prestaged: true` (Flare's `--prestaged`
requires rank and rendezvous fields that a single-host core rejects).

**Qualification state.** The published core passed offline `flare inspect`:
signatures verified, format payload v2, `ranks: 1`, `tensor_parallel: 1`,
`cluster: null`, selected deployment `gb10-tp1`, publisher Little Cedar Group.
The remote `model.safetensors` and `deployments/gb10-tp1/rank-0/graphs.safetensors`
LFS hashes match the signed local copy, and `publisher.json` / `README.md`
match byte-for-byte. **Not yet run:** a GB10 dual-name boot, the serving
protocol/API checks, and any decode ladder or quality/refusal evaluation. No
throughput or quality claim is made yet.

## Run

Install the plugin once on the host that runs sparkrun
([instructions](../ds4/FLARE-GLP-PLUGIN-INSTALL.md)), then:

```bash
sparkrun run recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml
```

Verify the live serve exposes both names and the `steering_scale` range before
running any client:

```bash
curl -s http://127.0.0.1:8000/v1/models
```

## Build, export, publish

The lane carries its arm64 GB10 image definitions and export/publish scripts,
reusing the shared `recipes/ds4/flare-glp-proxy/` source as the Docker build
context:

- [`Dockerfile.flare-muse-glimmer`](Dockerfile.flare-muse-glimmer) — single
  Rust stage compiling stock `flare` v0.7.9
  (`littlecedar/hyperflare-inference@1eb3ad4557466162a463270542217440d2ac24da`)
  and `flare-glp-proxy`. Build on an arm64 GB10 with
  `docker build -f recipes/muse/Dockerfile.flare-muse-glimmer -t littlecedar-flare:muse-glimmer-v0.7.9 recipes/ds4`.
- [`Dockerfile.flare-muse-glimmer-prepare`](Dockerfile.flare-muse-glimmer-prepare) —
  Ignition export/preparation image with the `littlecedar/hyperflare-recipes`
  GLP v3 Muse post-layer hook and the Muse-Glimmer build gates.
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

The published core's `flare inspect` reports `signatures_verified: true`,
`format: payload`, `format_version: 2`, `ranks: 1`, `tensor_parallel: 1`,
`cluster: null`, and one selected `gb10-tp1` deployment on rank `[0]`.
