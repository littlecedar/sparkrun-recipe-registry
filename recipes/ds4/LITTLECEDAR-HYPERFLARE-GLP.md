# Little Cedar Hyperflare-GLP stack

This document describes the `littlecedar` Hyperflare-GLP stack for
DeepSeek-V4.1-Flash-1214 on 4x DGX Spark (GB10, SM121): what it changes from
baseline Hyperflare-Inference, how the model-alias proxy and runtime plugin
work, which compatibility patches are carried, and where the serving image,
prepared core, and GLP steering vector come from.

The shipped production arm is
[`deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`](deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml).
It carries the `lcg_favorite` tag and serves one prepared TP=4 Flare core under two model names:

| Request model name | `steering_scale` | Result |
|:--|--:|:--|
| `deepseek-ai/DeepSeek-V4.1-Flash-1214` | `0.0` | Unsteered baseline |
| `deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless` | `1.0` | GLP-steered (GLP-L40 spec-v3 vector, layers 1-30) |

The recipe ships as the `lcg_favorite` production arm. `FLARE_AUTH=0`, the
proxy is not a TLS gateway, and the runbook records the remaining deployment
gates in
[the Flare weightless runbook](https://github.com/littlecedar/hyperflare-inference/blob/main/docs/flare-dsv41-weightless.md). This
document records architecture, patches, and provenance as verified on
2026-12-21; a result summary is intentionally left for a later addendum.

## Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Request flow and cache isolation](#request-flow-and-cache-isolation)
- [Components](#components)
  - [Serving image and prepared core](#serving-image-and-prepared-core)
  - [Model-alias proxy](#model-alias-proxy)
  - [Runtime plugin and executor](#runtime-plugin-and-executor)
  - [Recipe mods](#recipe-mods)
  - [Recipe configuration](#recipe-configuration)
- [Changes from baseline Hyperflare-Inference](#changes-from-baseline-hyperflare-inference)
- [Compatibility patches](#compatibility-patches)
  - [Hyperflare-Inference fork](#hyperflare-inference-fork)
  - [Hyperflare-recipes fork](#hyperflare-recipes-fork)
  - [Image and container compatibility](#image-and-container-compatibility)
  - [Proxy request normalization](#proxy-request-normalization)
  - [Sparkrun runtime and teardown compatibility](#sparkrun-runtime-and-teardown-compatibility)
- [Provenance and build lineage](#provenance-and-build-lineage)
- [Benchmarks](#benchmarks)
- [Open questions and verification notes](#open-questions-and-verification-notes)
- [References](#references)

## Overview

Baseline Hyperflare runs one prepared core from one Flare/Helios process and
serves the model name embedded in that core. The littlecedar stack adds a
per-request steering contract and an HTTP/WebSocket model-alias edge:

1. The preparation recipe carries GLP v3 steering in the exported core. The
   core declares a `steering_scale` core parameter (default `0.0`, inclusive
   range `[0.0, 4.0]`) and contains the baked projection directions. The model
   weights are not modified.
2. The Rust `flare-glp-proxy` sits in front of rank-0 Helios/Flare. It presents
   two model names, maps the steered name to the primary model name plus
   `core_parameters.steering_scale = 1.0`, and rewrites response model fields
   back to the steered name. Unsteered requests pass through without parameter
   injection.
3. Helios isolates prefix state between steering scales automatically by
   hashing resolved core parameters into `PrefixHistory`.
4. The registry's `flare-glp` sparkrun runtime plugin generates the structured
   Flare and proxy commands, starts a bash supervisor on rank 0, stages the
   published core from the Hugging Face cache, and runs a coordinated shutdown
   path through the `flare-glp-docker` executor.
5. Two lane-local mods prepare the container filesystem, optional API key, and
   the pinned GLP vector on every rank.

The stack is self-contained in this registry except for the two littlecedar
Hyperflare forks, the base model checkpoint, the GLP vector repository, and the
published core on Hugging Face.

## Architecture

```mermaid
flowchart LR
  subgraph Host["sparkrun host"]
    Recipe["Recipe: deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"]
    Plugin["flare-glp runtime plugin<br/>plugins/flare_glp_runtime.py"]
    Executor["flare-glp-docker executor<br/>coordinated teardown"]
    Recipe --> Plugin
    Plugin --> Executor
  end

  subgraph Cluster["4x DGX Spark (TP=4, one GPU per host)"]
    Proxy["flare-glp-proxy<br/>0.0.0.0:8000"]
    F0["flare rank 0 (Helios)<br/>127.0.0.1:18000"]
    F1["flare rank 1"]
    F2["flare rank 2"]
    F3["flare rank 3"]
    Supervisor["rank-0 bash supervisor<br/>flare + proxy"]
  end

  subgraph Data["Pinned data"]
    Core[("Published core snapshot<br/>littlecedar/...FLARE-Weightless<br/>@ff36ca70...")]
    Glp[("GLP vector GGUF<br/>msuiche/...GLP-L40<br/>@6f87d6a0...")]
  end

  Mods["Recipe mods<br/>flare-glp-launcher<br/>glp-vector-stage"]

  Plugin -->|"rank 0 command"| Supervisor
  Supervisor --> Proxy
  Supervisor --> F0
  Plugin -->|"ranks 1-3 commands"| F1
  Plugin --> F2
  Plugin --> F3
  Proxy -->|"HTTP / SSE / WebSocket"| F0
  F0 <-->|"RoCEv2 rendezvous :29800"| F1
  F0 <--> F2
  F0 <--> F3
  Core -.->|"hardlinked materialized tree<br/>serves model.safetensors"| F0
  Core -.-> F1
  Core -.-> F2
  Core -.-> F3
  Glp -.->|"baked at export<br/>staged and verified per rank"| Mods
  Mods -.->|"/cache/runtime/glp/vector.gguf<br/>/cache/runtime/flare/*"| F0
  Proxy --> Primary["deepseek-ai/DeepSeek-V4.1-Flash-1214<br/>steering_scale=0.0"]
  Proxy --> Steered["deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless<br/>steering_scale=1.0"]
```

The container mounts sparkrun's model-keyed runtime-cache leaf at
`/cache/runtime`. Despite the `vllm` runtime family name (kept to preserve the
existing runtime-cache leaf and model-distribution format), the serving process
is `flare` plus `flare-glp-proxy`; no vLLM code runs.

## Request flow and cache isolation

```mermaid
sequenceDiagram
  participant C as Client
  participant P as flare-glp-proxy :8000
  participant F as flare rank 0 (Helios) :18000
  participant H as Helios cache

  rect rgb(245, 245, 245)
    Note over C,H: Unsteered name: deepseek-ai/DeepSeek-V4.1-Flash-1214
    C->>P: Generation request with model=...-1214
    P->>P: No model alias or core_parameters injection<br/>(body borrowed unless Chat thinking alias rewrite)
    P->>F: Original body (or thinking-alias rewrite)
    F->>F: Resolve steering_scale default 0.0
    F->>H: PrefixHistory root hashes model identity +<br/>(steering_scale, 0.0 bits)
    F-->>P: Response with model=...-1214
    P-->>C: Pass-through stream/body
  end

  rect rgb(240, 248, 255)
    Note over C,H: Steered name: deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless
    C->>P: Generation request with model=...-1214-Weightless
    P->>P: Structural JSON splice<br/>model to primary, core_parameters.steering_scale to 1.0<br/>(keep existing caller value when allow_alpha_override=true)
    P->>F: Rewritten body with primary model name
    F->>F: Resolve steering_scale=1.0,<br/>clamp to declared range 0 to 4
    F->>H: PrefixHistory root hashes model identity +<br/>(steering_scale, 1.0 bits)
    F-->>P: Response with model=...-1214
    P->>P: Rewrite model fields to ...-1214-Weightless<br/>(JSON, SSE lines, WebSocket frames)
    P-->>C: Steered response
  end
```

Key properties:

- **One loaded core, two names.** Flare loads one prepared package and one TP=4
  runtime; the proxy maps the external alias to the primary model name. There
  is no second weight set and no per-alias process.
- **Steering is a core parameter.** The proxy injects
  `core_parameters.<param_name> = <alpha>` only for requests whose last
  top-level `"model"` matches the steered name. Helios resolves the parameter
  against the core contract, rejects undeclared keys, resolves the declared
  default `0.0` when the client omits it, and clamps explicit values to the
  declared `[0.0, 4.0]` range.
- **Prefix and snapshot cache isolation is automatic.** In
  `hyperflare-inference`, `RequestScheduler::plan_admission_with_core_parameters_and_salt`
  builds `PrefixHistory::with_core_parameters_and_salt` from the resolved core
  parameter values. `PrefixHistory` hashes the model identity, every
  `(name, canonical f32 bits)` pair, and an optional cache salt into its root
  digest (`helios/src/cache/hash.rs`). GPU checkpoints and their state
  snapshots are looked up by prefix keys derived from that history
  (`helios/src/cache.rs::lookup`). Requests at `0.0` and `1.0`, or at any
  different caller override, therefore cannot share prefix-cache checkpoints or
  their snapshots. The proxy itself keeps no response or prefix cache. There is
  no separate per-model-name cache partition to configure; isolation follows
  from the distinct resolved core-parameter value.
- **Readiness binds after steering verification.** The proxy verifies upstream
  `GET /v1/models` before binding its listen socket. The recipe uses port
  readiness (`readiness.inference: false`) so the proxy port only appears after
  upstream reports a core declaring `steering_scale` with a range covering
  `steered_alpha`.

## Components

### Serving image and prepared core

All six active Flare-GLP recipes (DeepSeek-V4.1, Mistral 5 NemoChonk, and
Muse-Glimmer) share one serving image built by
[`../../flare-glp/Dockerfile`](../../flare-glp/Dockerfile) through
[`../../flare-glp/build.sh`](../../flare-glp/build.sh). The canonical runtime
pin is [`../../flare-glp/pin.json`](../../flare-glp/pin.json); the recipe pins
the immutable digest as
`ghcr.io/littlecedar/littlecedar-flare@sha256:36caded5f9b72a9662e49fd84bf77dc889415dc1c59831c4d8004017ea190f17`.

- **Single Rust 1.94.1 build stage.** The image compiles two binaries:
  - `/usr/local/bin/flare` — the Hyperflare serving runtime built from
    `littlecedar/hyperflare-inference@1e4df71777b32b3d0befffe6f7f715f4ad0d95e6`
    (upstream v0.7.10 `94820e10` plus the four rebased fork preparation commits;
    see [Hyperflare-Inference fork](#hyperflare-inference-fork)).
  - `/usr/local/bin/flare-glp-proxy` — the model-alias proxy from
    [`../../flare-glp/flare-glp-proxy/`](../../flare-glp/flare-glp-proxy/).
- **Minimal arm64 runtime image.** Debian Trixie slim with `libibverbs1`,
  `ibverbs-providers`, and `ibverbs-utils` on arm64; non-root `flare` user
  (uid/gid `10001`); `ENTRYPOINT []`; `STOPSIGNAL SIGTERM`; Flare/Hyperflare
  license and notice files copied into `/usr/share/doc/flare/`. The image
  contains no prepared core, source checkpoint, or GLP GGUF.
- **No local source patches to stock Flare.** The Dockerfile fetches the exact
  fork commit, compiles `flare-cli` and the proxy, runs the proxy release tests,
  and gates the result on the v0.7.10 CLI surface (`--prestaged`,
  `--allow-origin`, `--scheduler-policy interactive`, `--memory-limit greedy`,
  `--pool-vram`/`--pool-ram`, hidden `--rendezvous-token-file` and
  `--expected-envelope`, proxy `--steered-alpha`/`--no-request-log`/
  `--trusted-proxies`/`--no-log-path`), plus dynamic linking and arm64 RDMA
  provider checks. Retired v0.7.9 scheduler/MTP/pool flag spellings are rejected
  by gate. The image is published from the pin manifest's `build_tag`
  (`ghcr.io/littlecedar/littlecedar-flare:v0.7.10-prep-1e4df717-proxy-log`);
  the recipe pins the immutable digest above. The three v0.7.9 GHCR digests
  remain available for rollback (`c5fd4f03…` DS4, `7ff32848…` Mistral,
  `ecf8b562…` Muse).

The prepared core is the published Hugging Face repository
`littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless` at
`ff36ca70ba088f733c220940948d35fece1ad077`. The recipe's `flare_glp.source`
pins the repository, revision, publisher namespace `littlecedar`, publisher
name `Little Cedar Group`, and Ed25519 public key
`cb58b9353ad2436a743ac5482354b2585e99d0823725a84abbdf4034ce7977ce`.

At serve time the `flare-glp` plugin:

- resolves the configured Hugging Face hub cache in this order: `HF_HUB_CACHE`,
  `HF_HOME/hub`, `$HOME/.cache/huggingface/hub`, then
  `/cache/huggingface/hub`;
- requires the snapshot directory
  `models--littlecedar--DeepSeek-V4.1-Flash-1214-FLARE-Weightless/snapshots/ff36ca70...`
  to contain `model.safetensors`, `weights/`, and `deployments/`;
- materializes a real-directory tree with hardlinks at
  `models--littlecedar--DeepSeek-V4.1-Flash-1214-FLARE-Weightless/flare-glp-materialized/ff36ca70.../`
  (`cp -RLl` into a temporary directory, validation that no symlinks or special
  files exist, then atomic rename); and
- serves `.../model.safetensors` directly, writes `publisher.json` and
  `trust.toml` under `/cache/runtime/flare/trust/` from `flare_glp.source`, and
  runs `flare inspect` on every rank before serving.

The configured HF cache must be writable and support hardlinks on one
filesystem; the runtime cache holds trust files, logs, the optional API key,
prefix-cache state, and Flare core-cache state, not a copy of the core.

### Model-alias proxy

[`flare-glp-proxy`](../../flare-glp/flare-glp-proxy/) is a small Rust crate
(`AGPL-3.0-or-later`, edition 2024) compiled with the serving image. Its entry
point is `src/main.rs`; HTTP routing and rewriting are in `src/proxy.rs`,
top-level JSON scanning/splicing is in `src/json_rewrite.rs`, and the stateful
`/v1/responses` WebSocket bridge is in `src/ws.rs`.

CLI surface and recipe values:

| Flag | Binary default | Recipe / plugin value | Purpose |
|:--|:--|:--|:--|
| `--listen` | `0.0.0.0:8000` | `host:port` = `0.0.0.0:8000` | External listen address |
| `--upstream` | `http://127.0.0.1:18000` | `internal_host:internal_port` | Rank-0 Flare/Helios upstream |
| `--primary-model` | required | `served_model_name` | Unsteered model name |
| `--steered-model` | required | `steered_model_name` | Steered alias |
| `--param-name` | `steering_scale` | `steering_param` | Helios `core_parameters` key |
| `--steered-alpha` | `1.0` | `steered_alpha` | Alpha injected for steered requests |
| `--allow-alpha-override` | `true` | `allow_alpha_override` | Honor caller-supplied `core_parameters.<param>` |
| `--max-body-bytes` | `134217728` (128 MiB) | `max_body_bytes` | Encoded and decoded request limit |
| `--api-key-file` | unset | set when `FLARE_AUTH=1` | Bearer key for startup `/v1/models` probe |
| `--startup-timeout` | `30s` | `proxy_startup_timeout` = `180s` | Upstream steering-verification bound |
| `--no-request-log` | unset (logging on) | set when `request_log: false` | Disable plain stderr request and completion log lines |
| `--no-log-path` | `/metrics,/health,/v1/models` | `no_log_path` list, rendered as repeated flags | Suppress request and completion log lines for exact URL paths; query strings do not affect matching |
| `--trusted-proxies` | empty | auto-detected sparkrun proxy node IP when `sparkrun proxy` runs; otherwise omitted | Comma-separated trusted proxy IPs/CIDRs whose forwarding headers are honored |

Startup and readiness:

- The proxy validates its configuration (HTTP upstream, nonempty and distinct
  model names, finite positive alpha), then probes upstream `GET /v1/models`.
- Connection failures, HTTP `502`, and HTTP `503` retry every 250 ms until the
  startup timeout. An HTTP `200` model list is accepted only if the first model
  card declares `core_parameters` with the requested parameter name and the
  declared range covers `steered_alpha`. Invalid JSON, an empty model list, an
  unexpected status, or a missing/insufficient parameter fails immediately.
- The listener is bound only after that check succeeds. On failure the proxy
  exits with status 2; the supervisor drains Flare. The proxy has no separate
  health route: `/health` falls through to Helios, whose `/health` endpoint
  returns `{"status":"ok"}` when healthy and awake (unauthenticated, per
  Hyperflare's API docs). Sparkrun's readiness uses that `/health` path after
  the proxy port appears.

Routing and request normalization:

- **Model discovery.** `GET /v1/models` appends a cloned steered card whose
  `id` is the steered name and whose matching `flare.core_parameters` default
  is `steered_alpha`. `GET /v1/models/<steered-model>` clones the primary card
  the same way; other model names pass through. `GET /v1/model/info` and
  `GET /model/info` duplicate the first data/result entry with `model_name` set
  to the steered name. `GET /api/tags` appends an Ollama-style steered entry
  whose digest is `sha256(original_digest + 0x00 + steered_model)`.
  `POST /api/show` rewrites the body model alias and renames
  `model_info.general.name` for steered requests.
- **Tokenization and count routes.** `POST /tokenize` and
  `POST /v1/messages/count_tokens` rewrite the model alias only; they do not
  inject `core_parameters` and do not rewrite a response model field.
- **Generation routes.** `POST /v1/chat/completions`, `POST /v1/completions`,
  `POST /v1/responses`, and `POST /v1/messages` run the structural JSON rewrite:
  - The scanner walks only top-level fields without deserializing nested
    arrays/objects. The last top-level `"model"` wins.
  - For a steered request, every top-level `"model"` value is replaced with the
    primary name, and `core_parameters` is populated with `param_name = alpha`.
    Missing `core_parameters` is inserted; `null` is replaced by an object; an
    object is merged while preserving exact raw JSON of sibling keys; when
    `allow_alpha_override` is true an existing key is kept. A non-object
    `core_parameters` is left untouched so Helios returns its own validation
    error.
  - Only the changed byte spans are spliced, preserving strict tool-schema
    JSON text. Unsteered requests with no edits borrow the original buffer with
    zero body copy.
  - For steered responses, top-level `"model"` and nested
    `"message"."model"` / `"response"."model"` fields equal to the primary name
    are rewritten to the steered name. SSE `data:` lines are rewritten
    incrementally; other response bytes pass through.
- **WebSocket `/v1/responses`.** A stateful bridge carries RFC 6455 sessions.
  It completes the upstream handshake before accepting the client upgrade so
  upstream HTTP rejections pass through rather than failing after `101`.
  Each `response.create` text frame sets the active steering state for that
  turn; steered create frames get the same model/parameter rewrite, and
  upstream text frames have model fields rewritten while the active turn is
  steered.
- **Body encodings and limits.** Rewritten routes decode exactly the Helios
  set (`identity`, `gzip`, `deflate`, `br`, `zstd` with `window_log_max(25)`),
  reject stacked or unknown encodings with `415` so a steered request cannot
  bypass model inspection, and enforce `max_body_bytes` on both encoded and
  decoded bodies (`413` when exceeded). Metadata routes use a 16 MiB response
  read limit. Rewritten routes strip `Accept-Encoding` on the upstream request
  so response bodies remain inspectable; passthrough routes stream raw bytes.
- **Headers and auth.** Client headers, including `Authorization` and
  `x-api-key`, are forwarded to the upstream. `--api-key-file` is used for the
  proxy's startup verification probe; the proxy does not inject keys into client
  requests and does not terminate TLS.
- **Shutdown.** The proxy handles `SIGTERM`/Ctrl-C, stops accepting, and drains
  in-flight connections for up to 10 seconds.

### Request logging

The proxy emits two plain single-line records per request on stderr:
`flare-glp-proxy: request ...` and `flare-glp-proxy: response ...`. The
supervisor inherits stderr into `/tmp/sparkrun_serve.log`, so
`sparkrun logs <recipe>` (`-n` and `-f`) shows the lines verbatim with Flare's
output. There is no JSONL file, audit file, rotation, or archive; the serve log
lives in the container's `/tmp` and is discarded with the container. Logging is
on by default. Set `request_log: false` in recipe defaults to render
`--no-request-log` and keep the same image; a relaunch is required.

```text
2026-12-22T12:34:56.789Z flare-glp-proxy: request rid=fgp-4242-7 rid_source=generated peer=192.0.2.20 client=203.0.113.12 client_source=x-real-ip trusted_peer=true forwarded_headers="forwarded: for=203.0.113.12; x-real-ip: 203.0.113.12" "POST /v1/chat/completions HTTP/1.1" model="deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless" steered=true steering_scale=1.0 request_bytes=12345
2026-12-22T12:34:58.123Z flare-glp-proxy: response rid=fgp-4242-7 rid_source=generated status=200 outcome=streamed streaming=true reply_bytes=5432 duration_ms=2334
```

The landing line is written after the request body and metadata are read and
before the upstream send; bodyless and passthrough routes log at entry. Fields
are fixed order: `rid`, `rid_source`, `peer`, `client`, `client_source`,
`trusted_peer`, `forwarded_headers`, the quoted request line (path only, query
stripped), `model` (last top-level requested model), `steered`,
`steering_scale`, and `request_bytes`. The completion line is written when the
response body ends, errors, or is dropped, with `status`, `outcome`
(`completed`, `streamed`, `client_disconnected`, or `upstream_error`),
`streaming`, `reply_bytes`, `duration_ms`, and an optional closed `error` code.
`request_bytes` and `reply_bytes` are body byte counts: `0` for a bodyless
request, `-` for an unbuffered streaming passthrough, and the raw encoded request
length before decompression. Generated request IDs are log-only
(`fgp-<pid>-<counter>` tokens are never forwarded upstream or echoed in response
headers);
a single incoming `X-Request-Id` matching `[A-Za-z0-9._:-]{1,128}` is logged as
`rid_source=client`, and existing forwarding of client-supplied
`x-request-id` is unchanged.

The direct TCP peer is always logged. Forwarding headers are trusted only when
the direct peer matches `--trusted-proxies`, a comma-separated list of IPs and
CIDRs (bare IP = `/32` or `/128`, IPv4-mapped IPv6 normalized, `/0` and invalid
ranges rejected, at most 64 entries). For a trusted peer the literal precedence
is `Forwarded`, then `X-Real-IP`, then `X-Client-IP`, then `X-Forwarded-For`;
the first header yielding a valid IP wins, else the peer is used. `Forwarded`
uses quote-aware comma elements and `for=` parameters with optional
brackets/ports, walks right to left skipping trusted hops, and rejects
`unknown`/`_obfuscated` values. `X-Real-IP` and `X-Client-IP` require exactly one
valid IP. `X-Forwarded-For` walks comma entries right to left, skips trusted
hops, takes the rightmost untrusted address, and never scans attacker entries
left of it. Malformed entries at or before the untrusted hop make that header
unusable. An untrusted peer never changes `client` from `peer`, but all four
forwarding headers are still logged sanitized in `forwarded_headers` so
discrepancies and spoofing are visible: control and non-printable characters
become `?`, quotes and backslashes are escaped, repeated headers comma-join, and
caps are 256 bytes per header and 512 bytes total.

WS `/v1/responses` logs a handshake request/response pair and one request/
response pair per `response.create` turn with `turn=<n>` and the same `rid`.
Turn sizes are frame payload bytes; only top-level `type`, `model`, and
`core_parameters` are parsed, and WS frame text is never logged.

Privacy: bodies, messages, tools, prompts, query strings, cookies,
`Authorization`, `X-Api-Key`, other headers, upstream error bodies, and WS frame
text are never logged. Only the requested model and steering scale (numeric
`-` when unknown, never the raw caller value), the four forwarding headers above,
and the path (capped at 256 bytes; model 256 bytes; rid 128 bytes) appear.

When `sparkrun proxy` runs on the control host, the plugin detects the service
through `GatewaySupervisor().is_running()` (fallback: the proxy `state.yaml`
profile, PID, and process identity), resolves the control node's source IP
toward the serving endpoint with `local_ip_for`, and passes that IP list as
`--trusted-proxies`. If the target is unavailable it falls back to non-loopback
local IPs; if none resolve it omits the flag with a warning. When the sparkrun
proxy service is not running, the flag is omitted and the proxy assumes direct
requests. A proxy running on another host is not visible to this detection, so
the flag stays unset and the `peer`/`client`/`forwarded_headers` fields expose
the discrepancy.

### Runtime plugin and executor

[`plugins/flare_glp_runtime.py`](../../plugins/flare_glp_runtime.py) registers
runtime `flare-glp` and executor `flare-glp-docker`. It is derived from the
shipped `sparkrun-flare` runtime/executor, keeping plain Flare serving
flag-for-flag while moving GLP configuration into structured recipe keys instead
of a `command:` shell wrapper.

- **Recipe contract.** The plugin requires an explicit `container:`, rejects
  `builder:` and `command:`, requires `executor: flare-glp-docker`, supports
  tensor parallelism only (one GPU per distinct host, `min_nodes <= tp`,
  multi-host requires `executor_config.network: host` and `/dev/infiniband`
  unless privileged), and caps the host count. It validates positive integers,
  booleans, finite floats, enum choices, size strings, conflicting flags, and
  `memory_limit` versus `gpu_memory_utilization`.
- **Structured flag mapping.** `_FLAGS` maps recipe keys to Flare CLI flags
  such as `--host`, `--port`, `--served-model-name`, `--max-concurrency`,
  `--memory-limit`, `--kv-cache-limit`, `--api-key-file`, `--trust-store`,
  `--publisher-keys`, `--core-cache`, `--embedding-table-*`,
  `--prefix-cache-*`, `--mtp-*`, `--roce-switch-only`, `--no-advertise`,
  `--offline`, and `--prestaged`. Unsupported keys (`prefix_cache_disk_transport`,
  `kv_cache_dtype`, `dtype`, `api_key`, `rank`, `rendezvous`, `gpus`,
  `max_concurrency`) fail validation with an explanation.
  `defaults.max_model_len` is validated as positive scheduler metadata and is
  not forwarded as a Flare flag. `gpu_memory_utilization` is translated to
  `--memory-limit`.
- **Published-source resolution.** With `flare_glp.source`, `package_path` is
  rejected and the package path is derived as
  `<configured hub cache>/models--<repo>/flare-glp-materialized/<revision>/model.safetensors`.
  The published-stage bash script validates the 40-hex revision and publisher
  fields, requires the snapshot and its three core entries, materializes the
  hardlinked tree, writes `publisher.json` and `trust.toml` (trust fingerprint
  is SHA-256 of the publisher public key bytes), runs `flare inspect` per rank,
  and reowns the trust files to the runtime-cache mount owner.
- **Process topology.** Rank 0 runs `flare-glp-supervisor head` with:
  - `flare run <package> --gpus 0 --host 127.0.0.1 --port 18000 ...`
  - `flare-glp-proxy --listen 0.0.0.0:8000 --upstream http://127.0.0.1:18000 ...`
  Ranks 1-3 run `flare-glp-supervisor worker` with `flare run ... --rank N
  --rendezvous <head>:<port>` and no proxy. The supervisor traps `TERM`/`INT`,
  logs `[flare-glp]` lines, and makes either rank-0 child exiting drain the
  other.
- **Defaults and readiness.** The plugin defaults `core_cache` to
  `/cache/runtime/flare/cores`, defaults `no_advertise` to true when the GLP
  proxy is active, uses `openai-chat-stream-v1` readiness with health path
  `/health`, exposes `/metrics?format=json` metrics decoding, and preserves the
  `vllm` runtime family for runtime-cache compatibility.
- **Coordinated Docker executor.** `FlareGlpDockerExecutor` adds a serve
  prologue that records `/tmp/sparkrun_serve.pid` and the process start time in
  `/tmp/sparkrun_flare.start`, and replaces the Docker liveness probe with a
  bash builtin `kill -0` because the minimal upstream image has no external
  `kill` executable. Its teardown helper (stdlib Python sent over SSH)
  verifies container labels (`sparkrun.distribution`, `sparkrun.runtime ==
  flare-glp`) and rank order, identifies the supervised `flare` process and
  verifies it has installed its `SIGTERM` handler before signaling, sends the
  drain signal to rank 0, waits for all ranks to exit within a bounded window,
  and only then removes or stops containers. Foreign containers are refused.

### Recipe mods

Both mods run as pre-exec hooks on every rank and fail closed on a
container-overlay `/cache/runtime`.

- **[`mods/flare-glp-launcher`](../../mods/flare-glp-launcher/README.md)** (`run.sh`)
  checks that `/cache/runtime` is a different filesystem from `/`, requires
  `FLARE_NODE_RANK`, creates and reowns
  `/cache/runtime/flare/{cores,logs,run,trust,prefix-cache}`, rotates its log,
  and generates a 48-hex-character `0600` API key from 24 random bytes at
  `/cache/runtime/flare/run/api-key` when `FLARE_AUTH=1`. With `FLARE_AUTH=0`
  the launch is keyless behind the fleet proxy.
- **[`mods/glp-vector-stage`](../../mods/glp-vector-stage/README.md)** (`run.sh`) is
  shared by the weightless arms. The recipe's `env:` overrides its defaults to
  the 1214 vector (`GLP_REPO`, `GLP_REVISION`, `GLP_FILE`, `GLP_SHA256`). It
  resolves the file in the configured hub cache under the pinned snapshot
  revision, fails with the exact `hf download` command when missing, verifies
  SHA-256 against the published digest, atomically stages it to
  `/cache/runtime/glp/vector.gguf` (`mv` after a verified temporary copy), skips
  a copy when the destination already matches, and reowns the directory. It
  never downloads or exports anything.

The exported Flare core already has the GLP directions baked in; changing the
GLP file or revision requires a new export. The runbook still requires the
vector mod and its distribution entry as the per-node integrity and
availability gate for the pinned vector.

### Recipe configuration

Key settings in
[`deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`](deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml)
(and the `-debloat-safe` production sibling, which keeps `20GiB` cache and
`kv_cache_limit: 10485760`):

| Setting | Value | Why |
|:--|:--|:--|
| `model` / `model_revision` | `deepseek-ai/DeepSeek-V4.1-Flash-1214` @ `1589ebaa...` | Selects the runtime-cache leaf and served metadata; the top-level checkpoint is not the served package. Changing it moves `/cache/runtime` and orphans trust/plugin state. |
| `flare_glp.source` | littlecedar core @ `ff36ca70...`, publisher `littlecedar` / `Little Cedar Group` | Published prepared core and production trust identity |
| `container` | `ghcr.io/littlecedar/littlecedar-flare@sha256:36caded5f9b72a9662e49fd84bf77dc889415dc1c59831c4d8004017ea190f17` | Public arm64 serving image digest from `flare-glp/pin.json` (Hyperflare-Inference v0.7.10 prep + fork preparation commits + request logging and `no_log_path`) |
| `runtime` / `executor` | `flare-glp` / `flare-glp-docker` | Structured runtime and coordinated teardown; the recipe-level executor overrides cluster `docker` |
| `min_nodes` / `max_nodes` | `4` / `4` | One TP rank per GB10 host |
| `distribution_config.models.entries` | littlecedar core @ `ff36ca70...`, GLP repo @ `6f87d6a0...` | Pulls missing gated snapshots into the HF cache and reuses complete ones; prevents fallback to the top-level checkpoint. Containers are omitted, so sparkrun distributes the pinned image digest by default. The WOPR cluster profile leaves per-launch model distribution to the shared BeeGFS cache, which already holds the snapshots. |
| `defaults.tensor_parallel` | `4` | TP=4 over four hosts |
| `defaults.port` / `host` | `8000` / `0.0.0.0` | Proxy listen address; not TLS-terminated and not authentication by itself |
| `defaults.internal_host` / `internal_port` | `127.0.0.1` / `18000` | Loopback Flare/Helios upstream behind the proxy |
| `defaults.rendezvous_port` | `29800` | Rank-0 TCP rendezvous for ranks 1-3 |
| `defaults.offline` / `prestaged` / `roce_switch_only` / `no_advertise` | `true` / `true` / `true` / `true` | Rank-local startup and switched CX7 RoCEv2; keep rank-0 Flare out of discovery behind the proxy |
| `defaults.max_model_len` | `1048576` | Scheduler KV-demand/fit metadata only; the plugin validates it but does not forward a Flare flag |
| `defaults.max_num_seqs` | `16` | Passed as `--max-concurrency`; scheduler concurrency/KV slot cap |
| `defaults.kv_cache_limit` | `8388608` (default); `10485760` (`-debloat-safe`) | Passed as `--kv-cache-limit`; default 8,388,608 tokens = 65,536 KV pages for desktop-full hosts; `-debloat-safe` keeps the 10,485,760-token cap (81,920 KV pages nominal), where the 2026-12-21 production boot (before `memory_limit`) self-limited to 81,009 pages (10,369,152 tokens) `limited by memory` |
| `defaults.memory_limit` | `"-7.9GiB"` | Passed as `--memory-limit=-7.9GiB`; explicit Flare host reserve replaces the implicit 8.1469 GiB reserve + 64 MiB headroom, freeing ~252.8 MiB to cover the 84-92 MiB KV shortfall and admit nominal 81,920 pages (10,485,760 tokens) at the `-debloat-safe` cap; not yet re-booted at this reserve |
| `defaults.embedding_table_storage` | `disk` | Engram stays disk-backed; plugin accepts `disk`/`ram` with conflict checks (upstream v0.7.9 removed the `hybrid` selector and folds whole-table promotion into `disk`), but the recipe stays on disk because table promotion exceeds safe headroom |
| `defaults.embedding_table_cache_size` | `16GiB` (default); `20GiB` (`-debloat-safe`) | Desktop-full host safe default; `-debloat-safe` keeps the 20 GiB size selected from the deterministic fixed-prompt profile in [`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md) |
| `defaults.embedding_table_resident_scales` | `true` | Pins Engram scales in host RAM per rank; requires disk storage |
| `defaults.embedding_table_workers` | `1` | Disk read worker count retained after the RAM A/B sweep in [`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md#retained-settings-and-decision) |
| `defaults.served_model_name` / `steered_model_name` | `...-1214` / `...-1214-Weightless` | External aliases owned by the proxy |
| `defaults.steered_alpha` / `steering_param` | `1.0` / `steering_scale` | Injected core parameter for steered requests |
| `defaults.allow_alpha_override` | `true` | Honors caller-supplied `core_parameters.steering_scale` on steered requests |
| `defaults.max_body_bytes` | `134217728` | 128 MiB encoded/decoded request limit for large prompts |
| `defaults.proxy_startup_timeout` | `180s` | Bound on upstream `/v1/models` steering verification; failed boots exit instead of stalling |
| `defaults.request_log` | unset (default `true`) | Plain stderr request/completion logging into the serve log; `false` passes `--no-request-log` |
| `defaults.no_log_path` | `[/metrics, /health, /v1/models]` | Exact URL paths whose proxy request and completion records are suppressed |
| `defaults.allow_origin` | unset | Optional exact browser origin or list rendered as repeated `--allow-origin` flags on rank-0 Flare only (v0.7.10 origin checks) |
| `env.GLP_REPO` / `GLP_REVISION` / `GLP_FILE` / `GLP_SHA256` | 1214 vector pins | Inputs to `glp-vector-stage` |
| `env.FLARE_AUTH` | `0` | Keyless smoke-test setting; `1` generates the shared 0600 key |
| `executor_config.entrypoint` | `""` | The upstream image entrypoint cannot run sleep/bash wrappers; the executor supplies the command |
| `executor_config.network` / `devices` / `cap_add` / `ulimit` | host / `/dev/infiniband` / `IPC_LOCK` / memlock + nofile | Multi-host RDMA and runtime requirements |
| `readiness.inference` / `port_timeout_s` / `health_timeout_s` | `false` / `600` / `300` | Proxy port binds only after upstream verification; timeouts let failed boots fail in minutes |

## Changes from baseline Hyperflare-Inference

Baseline here means upstream `NVIDIA/hyperflare-inference` at release
`v0.7.10` (`94820e10`) plus upstream recipes. The littlecedar stack changes these
areas:

| Area | Baseline Hyperflare-Inference | Little Cedar Hyperflare-GLP stack | Evidence |
|:--|:--|:--|:--|
| Serving runtime | Stock `flare`/Helios serving one prepared core | Same Flare/Helios serving code, compiled from the littlecedar fork pin `1e4df717` (v0.7.10 + four preparation commits); the fork delta is in Ignition preparation only | [`flare-glp/Dockerfile`](../../flare-glp/Dockerfile); littlecedar fork commits below |
| Model preparation | Upstream DeepSeek V4.1 preparation without GLP v3 | GLP v3 GGUF loader, projective steering contract, hyper-connection fold + attention writer wiring, baked directions in exported core | `littlecedar/hyperflare-recipes` fork @ `f6d78680` |
| Model presentation | One served model name | `flare-glp-proxy` presents unsteered and steered aliases from one core; injects `core_parameters.steering_scale` and rewrites responses | [`flare-glp-proxy/`](../../flare-glp/flare-glp-proxy/) |
| Sparkrun integration | `sparkrun-flare` runtime/executor; `command:` launch wrappers | `flare-glp` runtime plugin + `flare-glp-docker` executor: structured flags, rank-0 supervisor, published-source hardlink staging, coordinated teardown | [`plugins/flare_glp_runtime.py`](../../plugins/flare_glp_runtime.py); commits `a8797a5f`, `22971bb7` |
| Recipe and staging | Plain package path / local staging | Published core snapshot from HF cache with production trust; GLP vector staged and verified per rank; Engram and concurrency values tuned for this arm | Recipe; mods; [Flare weightless runbook](https://github.com/littlecedar/hyperflare-inference/blob/main/docs/flare-dsv41-weightless.md) |
| Compatibility edge | Helios drops top-level Chat `thinking` and rejects `chat_template_kwargs.thinking` | Proxy maps Chat `thinking` aliases to `enable_thinking` before forwarding | Commit `ebaef64b`; [`src/json_rewrite.rs`](../../flare-glp/flare-glp-proxy/src/json_rewrite.rs) |
| Container runtime | Upstream image entrypoint and toolset | Minimal Debian image with `flare` + `flare-glp-proxy`, cleared entrypoint, bash-builtin liveness probe, process-identity-aware teardown | Dockerfile; plugin; executor |

## Compatibility patches

No mod patches engine source files for the Flare arm. The compatibility work
lives in the two littlecedar forks, the build image, the proxy, and the sparkrun
runtime/executor.

### Hyperflare-Inference fork

`littlecedar/hyperflare-inference` branch `repin/v0.7.10-prep` at
`1e4df71777b32b3d0befffe6f7f715f4ad0d95e6` is four commits ahead of upstream
`NVIDIA/hyperflare-inference` tag `v0.7.10` (`94820e10`), rebased 2026-12-23:

| Commit | Change | Why it exists |
|:--|:--|:--|
| `aef86c1173a8ce11c0bb341193a8e1ec35e5d06e` | Open checkpoint sources `O_DIRECT` when accepted; cache resolved snapshot paths; reduce duplicate per-read validation | Mixed buffered `RootSource` and direct `b12x` opens on BeeGFS returned errno 121; symlink re-resolution on every read was expensive |
| `ef0f68558305b7efbaee15ddcfad284709968459` | Open only `.safetensors` checkpoint files `O_DIRECT`; keep metadata files buffered; align header inspection with direct fallback | Prevents metadata reads such as `model.safetensors.index.json` from failing with errno 121 while direct descriptors remain open |
| `cc3683cee1e98b94325ecdb3d8dbc8672dd67507` | Per-reader-thread aligned scratch and one-window bounded `preadv`; single post-read source validation | Removes the shared 64 KiB scratch lock serializing concurrent checkpoint reads on BeeGFS |
| `1e4df71777b32b3d0befffe6f7f715f4ad0d95e6` | Include indexed selector-handle attributes in `unbacked_sources` for AOT `aot_forward` | Shared packed-speculative stage templates guard on `selector_handles[0]`; warming a shared stage for the next layer failed with a Dynamo guard error |

All four commits touch Ignition preparation (`ignition/preparation/` and its
tests), not the Flare/Helios serving crates; they cherry-picked cleanly onto
v0.7.10. The serving image's config labels record `FLARE_REF` and the proxy
source revision (`org.littlecedar.flare.ref`,
`org.littlecedar.flare.proxy.revision`).

### Hyperflare-recipes fork

`littlecedar/hyperflare-recipes` branch `feature/glp-steering-deepseek` at
`f6d786809b1946fd46e8b32193ffb2a7a96b75a2` is four commits ahead of the base
`ba5776820a0dca643d7e05670f39bd5b9db4b3a6`:

| Commit | Change | Why it exists |
|:--|:--|:--|
| `3503c449432d07f166978f61de66bb646288d8db` | Add GLP v3 steering to DeepSeek V4.1 preparation: GGUF parser/validator, `glp-v3-hc-fold` format, `hc_fold_pre_engram` hook, writer offset for companion `o_proj`, `GLP_SCALE_MAXIMUM = 4.0`, Triton HC-mean fold kernel, decoder/bootstrap/contract wiring | Lets one exported core apply GLP directions per request without a second weight set |
| `c25f61a6d650a5b93853e4274073f77561a608ea` | Pair RoCE Engram row shard as `(rank, rows)` | Avoids `PreparedEngram` rejecting the three-tuple form during row-sharded prefill |
| `5556e11b9993dfe787840293c2fd9e6003ecb5bb` | Size Engram partial scratch to `max(512, packed_max_tokens)` for packed prefill | Prevents geometry-check failures for packed prefill graphs |
| `f6d786809b1946fd46e8b32193ffb2a7a96b75a2` | Pass complete packed-confidence kernel arguments | Fixes staged packed-speculative preparation kernel argument binding |

The GLP loader (`hyperflare_recipes/recipes/deepseek41/steering.py`) enforces
the vector contract before allocating device tensors: GGUF v3, F32 rank-1
direction tensors, `glp.mode == "project"`, `glp.spec_version == 3`,
`glp.hook_point == "hc_fold_pre_engram"`, mean stream convention, rank 1,
matching `glp.layer_ids_zero_based` and `direction.<N>` tensors, verification of
`glp.content_sha256`, and refusal of unimplemented clamp/v4 keys and probe
tensors. Direction `N` maps to layer `N`'s post-FFN fold (pre-Engram) and layer
`N - 1`'s companion attention `o_proj` writer. The preparation image fails its
build if the GLP loader/hook symbols are absent or if `GLP_SCALE_MAXIMUM != 4.0`.

### Image and container compatibility

- **Build gates in the shared serving Dockerfile.** Asserts the exact 40-hex
  `FLARE_REF`, runs `cargo test --locked --release` for the proxy, probes the
  hidden `flare run --prestaged --help` path and rejects an unknown flag, gates
  every plugin-rendered v0.7.10 flag (including `--allow-origin`,
  `--scheduler-policy interactive`, `--memory-limit greedy`, `--pool-vram`,
  `--pool-ram`, hidden `--rendezvous-token-file`/`--expected-envelope`) and
  rejects retired v0.7.9 scheduler/MTP/pool spellings, checks
  `flare-glp-proxy --help` exposes `--steered-alpha`, `--no-request-log`,
  `--trusted-proxies`, and `--no-log-path`, checks both binaries resolve shared
  libraries, and on arm64 checks `ibv_devinfo -l` and the mlx5 provider config.
- **Minimal runtime adaptations.** The runtime image is Debian Trixie slim
  with no external `kill` executable; the executor's liveness probe uses bash's
  `kill` builtin. The executor clears the image `ENTRYPOINT` because the
  upstream entrypoint cannot run the wrapper/sleep commands sparkrun needs. The
  recipe also sets host networking, `/dev/infiniband`, `IPC_LOCK`, and
  memlock/nofile limits required by multi-host RDMA serving.
- **Writable core cache.** Flare defaults to a core cache under the container
  home; the plugin injects `--core-cache /cache/runtime/flare/cores` for every
  serve command unless overridden, and the launcher mod creates/reowns that
  directory.
- **Published-core hardlinks.** Symlinks are removed from the serving core
  path: the stage script hardlinks snapshot blobs into a real-directory tree,
  validates that no symlinks/special files remain, and atomically publishes it.
- **Preflight gates in the preparation Dockerfile.** Verifies the recipes tree
  contains the GLP loader, hook, and HC-mean steering symbols; binds ignition,
  flare-heliopause, and flashinfer-python to the selected core source; checks
  dependency constraints; verifies Python imports, `ignition`/`flare` CLI
  surfaces, static linking, and arm64 RDMA provider config. The preparation
  image remains a local-only tag; no GHCR package is declared for it.

### Proxy request normalization

`ebaef64b853114ffc3fc06b86009fd79a78f04d3` adds a Chat Completions-only
compatibility rewrite for clients using the legacy `thinking` key:

- On `POST /v1/chat/completions` only, top-level `thinking` and
  `chat_template_kwargs.thinking` are remapped to `enable_thinking`.
- If `enable_thinking` is already present at the top level or inside the
  effective `chat_template_kwargs` object, every `thinking` key at both levels
  is removed so `enable_thinking` wins instead of producing two conflicting
  keys.
- The rewrite is span-local: it edits only key bytes, preserves nested strict
  JSON/tool schemas and generated content, and leaves the zero-copy fast path
  when no `thinking` key exists. Other protocols and endpoints are untouched.
  WebSocket `/v1/responses` frames do not apply the Chat thinking rewrite.

This exists because Helios drops top-level Chat `thinking` options and rejects
`chat_template_kwargs.thinking`, so legacy clients otherwise lost reasoning
control or received an invalid-request error.

### Sparkrun runtime and teardown compatibility

- **Executor selection.** The recipe declares `executor: flare-glp-docker`
  because the cluster profile can select `executor: docker`, while the plugin
  requires its coordinated-shutdown executor. `FlareGlpDockerExecutor` refuses
  teardown of containers whose labels do not identify the current sparkrun
  distribution and `flare-glp` runtime.
- **Bash-builtin liveness.** The executor's generated liveness check replaces
  `docker exec ... kill -0` with a bash builtin invocation.
- **SIGTERM-aware drain.** The serve prologue records the supervisor PID and
  process start time. The teardown helper checks `/proc/<pid>` identity, verifies
  that a bash supervisor has a `flare` child with `SIGTERM` caught (`SigCgt`
  bit), signals rank 0's supervisor, waits for every rank to exit/drain, and
  retains containers if it cannot confirm a safe drain.
- **Supervisor coupling.** On rank 0, either Flare or the proxy exiting causes
  the supervisor to terminate the other; on worker ranks, the worker exits when
  Flare exits. This pairs with the proxy's fail-closed startup: a
  missing/insufficient steering declaration exits 2 and tears down the rank-0
  serve rather than exposing an unsteered model under the steered name.
- **Published-source path.** `flare_glp.source` is a distinct recipe item owned
  by this plugin (not the plain `flare`/`ignition` plugin), so the default
  `flare` runtime remains untouched and does not collide with `flare-glp`.

## Provenance and build lineage

```mermaid
flowchart LR
  subgraph Upstream["Upstream baseline"]
    HFI["NVIDIA/hyperflare-inference<br/>v0.7.10 94820e10<br/>Apache-2.0"]
    HFR["local-inference-lab/hyperflare-recipes<br/>upstream/main ba577682<br/>Apache-2.0"]
    CKPT["deepseek-ai/DeepSeek-V4.1-Flash-1214<br/>@1589ebaad349c28fa53ee02584ff0b48c1728522<br/>MIT"]
    GLPPUB["msuiche/DeepSeek-V4.1-Flash-1214-<br/>msuiche-cyber-GLP-L40<br/>@6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2<br/>MIT, gated auto"]
  end

  subgraph Forks["Little Cedar forks"]
    LFI["littlecedar/hyperflare-inference<br/>branch repin/v0.7.10-prep<br/>@1e4df717 (4 commits ahead)<br/>v0.7.10-4-g1e4df717"]
    LFR["littlecedar/hyperflare-recipes<br/>branch feature/glp-steering-deepseek<br/>@f6d78680 (4 commits ahead)"]
  end

  subgraph Images["Registry build artifacts"]
    PREP["Dockerfile.flare-dsv41-weightless-prepare<br/>local-only tag littlecedar-flare-prepare:dsv41-weightless-acc2dca5"]
    SERVE["flare-glp/Dockerfile<br/>Rust 1.94.1 arm64<br/>build_tag from flare-glp/pin.json"]
    IMG["ghcr.io/littlecedar/littlecedar-flare<br/>@sha256:36caded5f9b72a9662e49fd84bf77dc889415dc1c59831c4d8004017ea190f17"]
    EXPORT["export-flare-dsv41-weightless-core.sh<br/>ignition export/join + flare inspect"]
    SIGN["publish-flare-dsv41-weightless-hf.sh<br/>ignition sign + HfApi upload"]
  end

  subgraph Published["Published artifacts"]
    CORE["littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless<br/>@ff36ca70ba088f733c220940948d35fece1ad077<br/>publisher: littlecedar / Little Cedar Group"]
    RECIPE["recipes/ds4/<br/>deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"]
  end

  HFI -->|"+4 preparation commits"| LFI
  HFR -->|"+4 GLP/DeepSeek commits"| LFR
  LFI --> PREP
  LFR --> PREP
  LFI --> SERVE
  SERVE --> IMG
  CKPT --> EXPORT
  GLPPUB --> EXPORT
  PREP --> EXPORT
  EXPORT --> SIGN
  SIGN --> CORE
  IMG --> RECIPE
  CORE --> RECIPE
  GLPPUB -.->|"pinned vector, staged/verified per rank"| RECIPE
```

The following pins were verified in the repository, in local checkouts of the
two forks, and against public Hugging Face and GHCR metadata on 2026-12-21;
the unified serving-image re-pin to Hyperflare-Inference v0.7.10 prep was
verified against anonymous GHCR metadata on 2026-12-23. Commit IDs and digests
are the authority; prose names are labels.

| Component | Source and pin | Artifact / digest | Notes and sources |
|:--|:--|:--|:--|
| Hyperflare-Inference upstream | `NVIDIA/hyperflare-inference`, tag `v0.7.10`, commit `94820e10a32ce33f981276e3a321e67b62901800` | Baseline source tree | Apache-2.0; GitHub API confirms `NVIDIA/hyperflare-inference` |
| Hyperflare-Inference fork | `littlecedar/hyperflare-inference`, branch `repin/v0.7.10-prep`, commit `1e4df71777b32b3d0befffe6f7f715f4ad0d95e6` (`v0.7.10-4-g1e4df717`) | Built into `flare` in the shared serving image; `FLARE_REF` label on the image config is `1e4df717...` | Four commits ahead of upstream v0.7.10; Apache-2.0; see [Hyperflare-Inference fork](#hyperflare-inference-fork) |
| Hyperflare-recipes upstream | `local-inference-lab/hyperflare-recipes`, base `ba5776820a0dca643d7e05670f39bd5b9db4b3a6` | Baseline recipes tree | Apache-2.0; `hyperflare_recipes` source |
| Hyperflare-recipes fork | `littlecedar/hyperflare-recipes`, branch `feature/glp-steering-deepseek`, commit `f6d786809b1946fd46e8b32193ffb2a7a96b75a2` (2026-12-17) | Built into the local preparation image only | Four commits ahead of base; Apache-2.0; see [Hyperflare-recipes fork](#hyperflare-recipes-fork) |
| Base model checkpoint | `deepseek-ai/DeepSeek-V4.1-Flash-1214`, revision `1589ebaad349c28fa53ee02584ff0b48c1728522` | Source weights for export; also top-level runtime-cache identity selector in the recipe | HF API on 2026-12-21: sha matches revision, `gated: false`, `license:mit`, created 2026-12-12, last modified 2026-12-14; recipe metadata: 552B, mxfp4, 1M context |
| GLP steering vector | `msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40`, revision `6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2`, file `glp.dsv41-flash-1214-GLP-40-L1-30.gguf` | SHA-256 `8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633`; HF tree API size 617,664 bytes | HF API on 2026-12-21: sha matches, `gated: auto`, `license:mit`, `base_model:deepseek-ai/DeepSeek-V4.1-Flash-1214`, tags include `weightless`, `control-vector`, `refusal-ablation`; recipe and runbook record GLP-L40 spec-v3, layers 1-30, alpha 1.0. HF repo README returned 401 anonymously, so card text was not re-read for this document. Loader contract is in `hyperflare-recipes` commit `3503c449`; staging and digest verification are in [`mods/glp-vector-stage`](../../mods/glp-vector-stage/README.md) and the export/publish scripts. |
| Published serving core | `littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless`, revision `ff36ca70ba088f733c220940948d35fece1ad077` | Prepared TP=4 GLP core; tree includes `model.safetensors`, `weights/tp4/rank-0..3`, `deployments/gb10-tp4-cluster/`, `README.md` | HF API on 2026-12-21: sha matches, `gated: auto`, `license:mit`, `base_model:deepseek-ai/DeepSeek-V4.1-Flash-1214`, tags include `flare`, `helios`, `gb10`, `sm121`, `glp-steering`; created 2026-12-17, last modified 2026-12-18. Publisher profile in recipe and runbook; trust generated from `flare_glp.source` at serve boot. |
| Serving image | `flare-glp/Dockerfile` via `flare-glp/build.sh`; `build_tag` in `flare-glp/pin.json` | `ghcr.io/littlecedar/littlecedar-flare@sha256:36caded5f9b72a9662e49fd84bf77dc889415dc1c59831c4d8004017ea190f17` | Shared by all six flare-glp recipes; pinned in `flare-glp/pin.json` and rewritten by `tools/repin-flare-glp.py`. GHCR manifest/config and labels verified anonymously; labels record `FLARE_REF` (`1e4df717...`) and the proxy source revision digest. Built with Rust 1.94.1; contains `flare` and `flare-glp-proxy`, no core/checkpoint/GLP file. Prior v0.7.9 digests remain for rollback. |
| Model-alias proxy | [`flare-glp/flare-glp-proxy`](../../flare-glp/flare-glp-proxy/) (Rust crate, `AGPL-3.0-or-later`) | Compiled into the serving image as `/usr/local/bin/flare-glp-proxy` | Introduced in commit `22971bb7`; Chat thinking alias normalization in commit `ebaef64b`; plain request/response serve-log lines added in commit `18f0aace`; exact-path `no_log_path` suppression added in `e75ec62b` and folded into the unified image. The image label records both `FLARE_REF` and the proxy source revision digest (`org.littlecedar.flare.proxy.revision`). |
| Preparation image | `Dockerfile.flare-dsv41-weightless-prepare`; local tag `littlecedar-flare-prepare:dsv41-weightless-acc2dca5` | Local-only build; no GHCR package declared | Bundles `ignition` with the GLP v3 recipes fork, `flare` for offline `flare inspect`, and `huggingface-hub`; built on arm64 GB10 per runbook |
| Registry recipe | [`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`](deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml) | Shipped arm (`lcg_favorite`) | Stack introduced in `22971bb7`; migrated to the `flare-glp` runtime plugin in `a8797a5f`; publisher-source and tune changes through `e13896c4` and `5384cf5d`; promoted with 20 GiB cache, 10,485,760-token KV cap and `max_num_seqs: 16` (kept by `-debloat-safe`); default arm uses desktop-full host safe defaults (16 GiB cache, 8,388,608-token KV cap); current pins are in the YAML |

The export and publishing pipeline is scripted in
[`export-flare-dsv41-weightless-core.sh`](export-flare-dsv41-weightless-core.sh)
and
[`publish-flare-dsv41-weightless-hf.sh`](publish-flare-dsv41-weightless-hf.sh):
verify the GLP digest on every host from the configured HF cache, run
`ignition export` / `ignition join` with the `sparkarena` TP=4 profile, verify
each rank with `flare inspect --json`, optionally create/sign with Ed25519
`ignition keygen` / `ignition sign`, write `publisher.json` and a model card,
then upload the signed core with `HfApi.upload_large_folder` (Xet high
performance mode). The preparation image remains local-only; the serving image
is the published GHCR package.

## Benchmarks

Benchmark results for this stack are not summarized in this document. Add the
summary here once the remaining testing is complete, citing the receipts and
dates instead of copying unverified numbers.

Existing measurement and evidence documents:

- [Flare weightless runbook](https://github.com/littlecedar/hyperflare-inference/blob/main/docs/flare-dsv41-weightless.md) —
  dual-name pre-shipping evidence, readiness/timeout evidence, and production
  qualification gates.
- [`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md) —
  deterministic fixed-prompt Engram cache profile and warm-reuse/KV-capped
  sweep, the 2026-12-21 shipped production boot (before `memory_limit`;
  self-limited to 81,009 KV pages; min MemAvailable 7.21-7.72 GiB, below the
  8.15 GiB floor reference; one boot+smoke, no steady-state throughput),
  self-repeating row-cache impact and RAM A/B sweeps, dual-name quality/refusal
  evidence, and hybrid-storage geometry.
- [`comparison-1017-1214.md`](comparison-1017-1214.md) — 1017 vs 1214
  comparison, including GLP-L40 vector limits.
- [`recipes/ds4/README.md`](README.md) — lane index and related measurement
  notes.

## Open questions and verification notes

Verified for this document on 2026-12-21:

- Read the recipe, runtime plugin, executor, proxy source/tests, both
  Dockerfiles, build/export/publish/verify scripts, both mods, lane docs, and
  the two local fork checkouts.
- Matched the recipe's revision fields and digests against the local git
  history and the public HF API for the model checkpoint, GLP repository, and
  published core.
- Read the serving image's GHCR manifest and config for the pinned digest
  (architecture, creation time, labels, config digest).
- Confirmed the two fork commit ranges against the local checkouts' upstream
  branches and checked the image label's `FLARE_REF`.

Not independently verified here (open items):

- **Gated GLP card text.** The GLP repository is access-gated (`gated: auto`);
  its README returned HTTP 401 anonymously. The license, base model, tags, and
  release metadata came from the HF API; the spec-v3 / layers-1-30 / alpha-1.0
  properties come from the recipe, runbook, and filename plus the loader
  contract. A future check with an accepted account should record the card's
  vector metadata and an independent SHA-256 of the 617,664-byte file.
- **Proxy build provenance label.** Resolved in the unified serving image: its
  config labels record both `org.littlecedar.flare.ref=1e4df717...` and
  `org.littlecedar.flare.proxy.revision=sha256:513530c6...`, matching
  `flare-glp/pin.json` and the proxy source digest checked by
  `flare-glp/build.sh --check`.
- **Preparation image provenance.** The preparation image default
  `littlecedar-flare-prepare:dsv41-weightless-acc2dca5` is local-only and has no
  published digest. Reproducing the export requires rebuilding it from the
  pinned Dockerfile/fork inputs on an arm64 host.
- **Core and vector bytes.** This document did not re-download or byte-hash the
  published core or GLP GGUF; the recipe, mod, and export/publish scripts carry
  the pins and verification steps. The benchmark addendum should cite the
  receipt that records the actual digest checks.
- **Staged vector vs baked directions.** The prepared core bakes the GLP
  directions at export, while `glp-vector-stage` still stages and verifies
  `/cache/runtime/glp/vector.gguf` on every rank. The runbook requires the mod
  and distribution entry as integrity/availability checks; whether a later
  runtime will read the staged file or the mod will remain purely a pairing
  gate is not stated in the current tree.
- **Production qualification.** The recipe ships as the `lcg_favorite`
  production arm with `FLARE_AUTH=0`; deployment still requires the TLS and
  access-control gates in the runbook. Recorded dual-name evidence carries the
  steered refusal anomalies noted in the runbook.

## References

- Recipe:
  [`deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`](deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml)
- Runbook:
  [Flare weightless runbook](https://github.com/littlecedar/hyperflare-inference/blob/main/docs/flare-dsv41-weightless.md)
- Plugin install:
  [`FLARE-GLP-PLUGIN-INSTALL.md`](FLARE-GLP-PLUGIN-INSTALL.md)
- Lane index: [`recipes/ds4/README.md`](README.md); registry index:
  [`README.md`](../../README.md)
- Runtime plugin and executor:
  [`plugins/flare_glp_runtime.py`](../../plugins/flare_glp_runtime.py)
- Proxy crate:
  [`flare-glp-proxy/Cargo.toml`](../../flare-glp/flare-glp-proxy/Cargo.toml),
  [`flare-glp-proxy/src/main.rs`](../../flare-glp/flare-glp-proxy/src/main.rs),
  [`flare-glp-proxy/src/proxy.rs`](../../flare-glp/flare-glp-proxy/src/proxy.rs),
  [`flare-glp-proxy/src/json_rewrite.rs`](../../flare-glp/flare-glp-proxy/src/json_rewrite.rs),
  [`flare-glp-proxy/src/client_ip.rs`](../../flare-glp/flare-glp-proxy/src/client_ip.rs),
  [`flare-glp-proxy/src/request_log.rs`](../../flare-glp/flare-glp-proxy/src/request_log.rs),
  [`flare-glp-proxy/src/ws.rs`](../../flare-glp/flare-glp-proxy/src/ws.rs)
- Mods:
  [`mods/flare-glp-launcher/README.md`](../../mods/flare-glp-launcher/README.md),
  [`mods/flare-glp-launcher/run.sh`](../../mods/flare-glp-launcher/run.sh),
  [`mods/glp-vector-stage/README.md`](../../mods/glp-vector-stage/README.md),
  [`mods/glp-vector-stage/run.sh`](../../mods/glp-vector-stage/run.sh)
- Images and scripts:
  [`flare-glp/Dockerfile`](../../flare-glp/Dockerfile),
  [`flare-glp/pin.json`](../../flare-glp/pin.json),
  [`flare-glp/build.sh`](../../flare-glp/build.sh),
  [`Dockerfile.flare-dsv41-weightless-prepare`](Dockerfile.flare-dsv41-weightless-prepare),
  [`build-flare-dsv41-weightless-images.sh`](build-flare-dsv41-weightless-images.sh),
  [`build-flare-dsv41-weightless.sh`](build-flare-dsv41-weightless.sh),
  [`export-flare-dsv41-weightless-core.sh`](export-flare-dsv41-weightless-core.sh),
  [`publish-flare-dsv41-weightless-hf.sh`](publish-flare-dsv41-weightless-hf.sh),
  [`verify-flare-dsv41-weightless.sh`](verify-flare-dsv41-weightless.sh)
- Benchmark/evidence docs:
  [`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md),
  [`comparison-1017-1214.md`](comparison-1017-1214.md)
- Upstream Hyperflare-Inference:
  <https://github.com/NVIDIA/hyperflare-inference/tree/94820e10a32ce33f981276e3a321e67b62901800>
- Little Cedar Hyperflare-Inference fork:
  <https://github.com/littlecedar/hyperflare-inference/tree/1e4df71777b32b3d0befffe6f7f715f4ad0d95e6>
- Little Cedar Hyperflare-recipes fork:
  <https://github.com/littlecedar/hyperflare-recipes/tree/f6d786809b1946fd46e8b32193ffb2a7a96b75a2>
- Base model:
  <https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214/tree/1589ebaad349c28fa53ee02584ff0b48c1728522>
- GLP vector:
  <https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40/tree/6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2>
- Published serving core:
  <https://huggingface.co/littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless/tree/ff36ca70ba088f733c220940948d35fece1ad077>
