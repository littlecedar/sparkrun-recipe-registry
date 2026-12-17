Sweep exit code: `1` (0 clean, 1 drift, 2 could not run)

Run: https://github.com/littlecedar/sparkrun-recipe-registry/actions/runs/49857063814

# Pin refresh sweep — 2026-12-16T17:17:47Z

121 recipes, 131 model pins, 121 container pins, 41 build inputs; **3 drift row(s)**, 1 accepted hold(s), 1 report-only row(s), exit 1.

| class | arm | field | pinned | observed | reason |
|---|---|---|---|---|---|
| `container-floating` | `recipes/ds4/zz-deepseek-v4.1-flash-1017-weightless-tp4-1m.yaml` | `container` | `spark-ds41f:1107` | `-` | tag without a digest: a re-push silently moves the arm; tag existence unverified (HTTP 401) |
| `model-stale-weights` | `recipes/qwen4/qwen4-35b-a3b-mxfp4-fp8attn-solo-vllm.yaml` | `model` | `63bd878fce33430104b558ccff51f36b01b9a807` | `02f9b7fa115254c520bf03f086b1dc5619b69243` | 5 weight file(s) changed since the pin: model-00084-of-00131.safetensors, model-00086-of-00131.safetensors, model-00090-of-00131.safetensors |
| `build-input-floating` | `recipes/ds4/Dockerfile.tensorfold-dsv41` | `ARG TENSORFOLD_REF` | `-` | `-` | ARG has no default: the tree cannot reproduce the build |

## Report-only (no re-pin proposal, no gate)

A moved release digest and a docs-only model change cannot improve a served arm's performance: they are printed for review and never become a re-pin item or a gating row.

| class | arm | field | pinned | observed | reason |
|---|---|---|---|---|---|
| `model-stale-docs` | `recipes/cybersec/nex-n2.5-mini-uncensored-nvfp4-sglang.yaml` | `model` | `a882e5378e2dbde18ab6a17c4e9082ee476550fa` | `58518dfda388427c48f8f5732abfe38c97aa108e` | only non-weight files changed since the pin: README.md |

## Accepted holds (reported, not gating)

| class | arm | field | pinned | since | reason |
|---|---|---|---|---|---|
| `container-newer-release` | `recipes/cybersec/nex-n2.5-mini-uncensored-nvfp4-sglang.yaml` | `container` | `lmsysorg/sglang:dev-cu13@sha256:1f2a1a575a425bb9aeb842019d32e122ae21550816fd02488fb8c98849d6f0b4` | 2026-10-22 | the five cybersec/qwen3 sglang arms are deliberately digest-frozen per lane policy: `dev-cu13` is a moving tag, each arm boots the exact digest it was measured on, and a bump needs its own boot + receipt. |

## llama.cpp

Upstream `ggml-org/llama.cpp@master` head `451ada150871b11dc8efd4c0111421797f6323ea` (2026-12-16T16:56:37Z), latest release `v1.2.0`.

| need | upstream supports | evidence |
|---|---|---|
| `graph_mtp` | **yes** | 'graph_mtp' found in src/models/mellum.cpp |

| source | repo | ref | status | behind_by |
|---|---|---|---|---|
| `recipes/decision/Dockerfile.llama-cpp-decision2` | `Xunzhuo/llama.cpp` | `3c64a581d4f95bb2de409d383741fa5b18d84345` | pin-current | 1878 |
| `recipes/explore/Dockerfile.llamacpp-upstream` | `ggml-org/llama.cpp` | `-` | build-input-floating | None |
| `recipes/decision/sol-2b-decision2-gguf-llamacpp.yaml` | `littlecedar/dgx-spark-llama-cpp` | `decision2-3c64a58-cu135` | image pin (publisher newest `?` ) | - |
