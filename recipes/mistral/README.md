# Mistral 5 NemoChonk Nano on DGX Spark — `mistral`

Mistral 5 NemoChonk Nano 95B-A7B Preview served on one DGX Spark (GB10, SM121)
through the registry's [`flare-glp`](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) runtime
plugin: stock Hyperflare `flare` behind the Rust `flare-glp-proxy` model-alias
proxy, with baked GLP v3 learned-read steering.

The lane carries one arm:

- [`nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml`](nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml)
  — TP=1, 1,048,576-token context, dual-name stock and GLP-steered serving.

## Arm

| | |
|:--|:--|
| Recipe | `recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml` |
| Runtime | `flare-glp` (`plugins/flare_glp_runtime.py`); [install the plugin](../ds4/FLARE-GLP-PLUGIN-INSTALL.md) on the host that runs sparkrun before the first boot |
| Model | [`mistralai/NemoChonk-Nano-95B-A7B-Preview`](https://huggingface.co/mistralai/NemoChonk-Nano-95B-A7B-Preview) at `734979ee6f2e51b194a223139ce58b00f7a6dde2` (95.2B total, 6.7B active, MXFP4, 1M context, text+image input) |
| Served names | `mistralai/NemoChonk-Nano-95B-A7B-Preview` (unsteered, `steering_scale=0.0`) and `mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless` (GLP-steered, `steering_scale=1.0`) from one loaded TP=1 core |
| Core | Published TP=1 GLP core [`littlecedar/NemoChonk-Nano-95B-A7B-Preview-FLARE-Weightless`](https://huggingface.co/littlecedar/NemoChonk-Nano-95B-A7B-Preview-FLARE-Weightless) at `4644d25c275a354b6a62c058da2d8fe4d4676fa2` |
| Image | `ghcr.io/littlecedar/littlecedar-flare@sha256:7ff328486464e04cc204b8f432c9a67d73dc6091c927eb29fbf6bd1493d98342` — digest-pinned public arm64 serving image (Hyperflare `flare` v0.7.9 `1eb3ad45` + `flare-glp-proxy`) |
| Vector | [`msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP`](https://huggingface.co/msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP) at `d4f290d2675b34bb43628e1ca04dcb85c96e5ba3`, `nemochonk-read-rank3-v3.gguf`, SHA-256 `0eb2f33e75ccbcf72ab8db7cb96794217598edbb7c18748ceadf2e31b9e03337` — rank-3 orthonormal directions over layers 10–36 of 40 fused blocks, `project` mode, α 1.0 |
| Topology | TP=1, one GB10 node, one rank |
| Context / concurrency | `max_model_len: 1048576`; `max_num_seqs: 8`; `memory_limit: "-12GiB"` |
| Mods | `mods/flare-glp-launcher` and `mods/glp-vector-stage` (shared root mods; the vector mod verifies the cached GGUF digest before serving) |
| License | Mistral 5 Ecosystem Open-Weight License (`other`; Model-as-a-Service / revenue-gated — `📜`). The vector repository is `gated: auto`, so a cache miss needs a Hugging Face token with that repository's release accepted. |

**What it serves.** One prepared TP=1 Hyperflare core under two model names:
stock `mistralai/NemoChonk-Nano-95B-A7B-Preview` and GLP-steered
`mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless`. Flare applies the baked
GLP v3 vector in FP32 at block-final wide-residual reads only, so unsteered
output stays bit-exact at `steering_scale=0.0`; Helios hashes
`core_parameters` into `PrefixHistory`, isolating cached unsteered and steered
requests on one loaded core. The model accepts text and images and returns
text.

**Defaults and host memory.** `FLARE_AUTH=0` serves keyless, and the plugin
renders `--max-concurrency 8`, `--memory-limit=-12GiB`, and the
`flare-glp-proxy` dual-model arguments.
`memory_limit` is an explicit host reserve: on a 121.7 GiB GB10 node the
2026-12-22 local boot planned `61.25 GiB loaded · 43.26 GiB cache budget ·
reserve 12GiB · KV auto-capped at 8 contexts · 112000 KV pages · 1141 shared
snapshot slots`, allocated 43.2 GiB (7,168,000 KV tokens, memory-limited), and
left **10.1 GiB MemAvailable**. Omitting `memory_limit` let Flare's implicit
8.1 GiB reserve leave only 6.6 GiB MemAvailable, below the 8.15 GiB desktop
floor. The arm is single-host, so it deliberately does **not** set
`prestaged: true`: Flare's `--prestaged` requires `--rank` and `--rendezvous`
and rejects `--rendezvous` on a single-host core.

**Local GB10 evidence (2026-12-22, one GB10 node).** Warm single-node boot with the
serving image and staged development core: port-open TTR 14.8 s, HTTP-ready
14.8 s, `/health` `{"status":"ok"}`, `/v1/models` advertising both names with
`steering_scale` range `[0.0, 1.0]`. The lane verifier passed **6/6**:
`GET /v1/models`, slash-containing `GET /v1/models/{model}`, `/tokenize`
(identical 6-token count for both names), non-streaming and SSE
`/v1/chat/completions`, non-streaming `/v1/responses` for both names plus an
explicit `steering_scale=0.5` override, and RFC 6455 WebSocket
`/v1/responses` for both names. This is a boot + protocol smoke, not a decode
ladder; no C1/C2/C5/C10 throughput claim is made yet.

## Run and verify

Install the plugin once on the host that runs sparkrun
([instructions](../ds4/FLARE-GLP-PLUGIN-INSTALL.md)), then:

```bash
sparkrun run recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml
```

Verify a live serve (all six protocol checks):

```bash
recipes/mistral/verify-flare-mistral-weightless.sh --base-url http://127.0.0.1:8000
```

## Build, export, publish

The lane carries its own arm64 GB10 build/export/publish scripts, reusing the
shared `recipes/ds4/flare-glp-proxy/` source as the Docker build context:

- [`Dockerfile.flare-mistral-weightless`](Dockerfile.flare-mistral-weightless) —
  single Rust stage compiling stock `flare` v0.7.9
  (`littlecedar/hyperflare-inference@1eb3ad4557466162a463270542217440d2ac24da`)
  and `flare-glp-proxy`, plus the model license and third-party notices.
- [`Dockerfile.flare-mistral-weightless-prepare`](Dockerfile.flare-mistral-weightless-prepare) —
  Ignition export/preparation image with the
  `littlecedar/hyperflare-recipes` GLP v3 learned-read recipe hook and the
  Mistral 5 build gates.
- [`build-flare-mistral-weightless-images.sh`](build-flare-mistral-weightless-images.sh) —
  builds both images on an arm64 DGX Spark, supports `--dry-run`,
  `--push-images`, and `--distribute-hosts`.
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
