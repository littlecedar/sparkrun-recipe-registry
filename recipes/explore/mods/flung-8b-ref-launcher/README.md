# flung-8b-ref-launcher

Reference serve for `IteraCompute/flung-8b-NVFP4` (eval-only arm
`recipes/explore/flung-8b-bf16-language-flow-transformers.yaml`), an
unaffiliated community NVFP4 derivative of `black-forest-labs/flung-8b`.

## What the artifact is (probed 2026-12-16)

| field | value |
|:--|:--|
| parameters / dtype | 9.03B parameters; W4A16 NVFP4 quantized linears (`compressed-tensors` `nvfp4-pack-quantized`, group_size=16) with BF16 flow/time heads, embeddings and output head |
| footprint | 6.28 GiB (6.74 GB) of safetensors across 2 shards, down 62.7% from the 16.82 GiB BF16 base |
| architecture | `FlungModel`, `model_type: flung`; `auto_map` maps `AutoConfig`→`FlungConfig` and `AutoModel`→`FlungModel` only (no `AutoModelForCausalLM`) |
| shape | `d_model` 3584, depth 34, 56 heads, vocab 151936; `flow_map: true`, `self_conditioning: true` |
| decoding | non-autoregressive language flow: 128-token blocks (`sampler_fixed.block_size`) with a flow-matching sampler; generation defaults `steps 64, temperature 0.3, top_p 0.9, max_new_tokens 2048, seed 1973, stable_stop 4` |
| context | no `max_position_embeddings` in `config.json`; this serve caps the prompt instead (16384 tokens) |
| saved with | `transformers_version: 5.13.0` — the image pins exactly that |
| license | CC BY-NC 4.0 (base weights, NVFP4 derivative and custom code; Black Forest Labs attribution preserved); tokenizer files Apache-2.0 |

## Engine decision

- **vLLM / SGLang — cannot load.** Both resolve `architectures: [FlungModel]`
  against their own model registries; `auto_map` remote modeling is not a
  serving path. Block-parallel flow decoding is not an autoregressive
  paged-attention graph either.
- **llama.cpp — cannot load.** Upstream has no `flung` architecture, and the
  repo ships safetensors only, no GGUF. The only named alternative is a
  third-party `llama.cpp-flung.patch` pinned to llama.cpp `0a06981`; that is
  not a mainline engine and is out of scope for this arm.
- **transformers reference — the only constructible route**, which is what
  this mod runs with `--trust-remote-code`. `serve.py` loads through
  `AutoModel` (the entry the checkpoint actually declares), calls the
  checkpoint's own `generate_chat()` with `max_new_tokens`/`block_size` when
  its signature accepts them, and leaves the sampler's `generation_defaults`
  alone — overriding them would measure a sampler the checkpoint did not ship.
  The NVFP4 export keeps the same `auto_map` files and generation contract as
  the BF16 base, so the serve contract is unchanged.

## Image and versions

`recipes/explore/Dockerfile.flung-8b-transformers` starts from the lane's
digest-pinned `vllm/vllm-openai:v0.33.0` arm64 carrier (torch 2.14.0+cu130)
and installs `transformers==5.13.0` with `--no-deps`. The carrier's own
transformers pin is 5.20.2 (vLLM requires 5.16.1–5.20.0), but vLLM is never
invoked here: the image supplies torch/CUDA and the HTTP stack, while the
reference server imports transformers only. 5.13.0 is the version the
checkpoint's `config.json` records, i.e. the only evidence of a tested
environment for the remote code this arm exercises. The NVFP4 loader also
needs `compressed-tensors >= 0.15.0` (transformers 5.13.0's own gate); vLLM
0.33.0 pins `compressed-tensors==0.17.0`, which ships the pure-torch
`nvfp4-pack-quantized` packing/decompression path, so the carrier already
satisfies it. `run.sh` fails closed unless both versions are present. The
published image and the recipe's `container:` pin are the same digest
(`ghcr.io/littlecedar/dgx-spark-transformers-flung:5.13.0-flung8b`).

## What a boot would test

1. the 6.28 GiB NVFP4 checkpoint loads through `AutoModel` + the repo's
   `auto_map` (`FlungModel` / `FlungConfig`) with `compressed-tensors`
   decompression on GB10/sm_121;
2. `generate_chat()` produces a coherent block at all under the checkpoint's
   own sampler defaults;
3. the sampler honors its 128-token block size and a chat completion returns
   through `/v1/chat/completions`;
4. the reference route's cost (Python sampler loop per block) — a correctness
   probe, never a serving benchmark.

Readiness is port + `/health`. The route answers both non-streaming and SSE
requests: llama-benchy streams and times decode from chunk arrivals, so
`serve.py` emits one content delta per token, `token_ids` on the choice, the
moment its 128-token block lands (blocks of a reply share an arrival time
because they really do become available together; the first delta waits one
whole block, so TTFT is not a first-token latency). Probe numbers, not serving
numbers. The build gate in `run.sh` names the exact transformers and
compressed-tensors versions and remote-code surface the pinned carrier must
provide.
