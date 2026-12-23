# glp-vector-stage

Shared pre-exec staging for the GLP-steered ("weightless") arms in the ds4,
mistral and muse lanes: the 1017 Aneda pair
([`deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml`](../../recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml),
[`deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml`](../../recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml)),
the archived 1017 vLLM weightless recipe
([`attic/ds4/zz-deepseek-v4.1-flash-1017-weightless-tp4-1m.yaml`](../../attic/ds4/zz-deepseek-v4.1-flash-1017-weightless-tp4-1m.yaml)),
the 1214 Flare weightless recipes
([`deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`](../../recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml),
[`deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe.yaml`](../../recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe.yaml)),
the archived 1214 SGLang weightless arm
([`attic/ds4/deepseek-v4.1-flash-1214-knapcio-tp4-1m-sglang-weightless.yaml`](../../attic/ds4/deepseek-v4.1-flash-1214-knapcio-tp4-1m-sglang-weightless.yaml)),
and the Mistral 5 NemoChonk Nano TP=1 arm
([`nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml`](../../recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml)),
and the Muse-Glimmer 1.5 30B NVFP4 TP=1 arm
([`muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml`](../../recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml)).

The steering artifact is a GLP (GGUF Layer Projection) control vector: per-layer unit
directions, fp32, no weights. The engine projects it out of a request's residual stream
(`h ← h − α·(h·d̂)d̂`) at serve time; the checkpoint is never modified. The pins come
from the recipe's env (`GLP_REPO`, `GLP_REVISION`, `GLP_FILE`, `GLP_SHA256`), and the
defaults are the shipped 1017 vector
[msuiche/DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-27-L11-37-a3.5][vector]
(MIT, access-gated) at `b16335ab`, sha256 `24e97d41…442e`, 27 layers, α 3.5. The 1214
recipes pin [msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40][vector-1214] at
`6f87d6a0`, sha256 `8361f1d18…`, α 1.0 over layers 1–30. The Mistral 5 recipe pins
[msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP][vector-mistral] at
`d4f290d2`, sha256 `0eb2f33e…`, rank-3 orthonormal directions over layers 10–36 of 40
fused blocks, α 1.0. The Muse-Glimmer recipe pins
[msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP][vector-muse] at
`f362c111`, file `muse-glimmer-15-ref-last-L4-51-a09-v3.gguf`,
sha256 `b9a5a0cb…dbdb26`, rank 1 over layers 4–51, α 0.9 (gated RUA).

## What it does

`run.sh` runs as root before the serve command, on every rank:

1. refuses a `/cache/runtime` that is not sparkrun's runtime-cache bind mount (same
   filesystem as `/` = the container overlay) — the staged vector would otherwise die with
   the container and the next boot would fail after the weights are already loaded;
2. resolves the file in the node's hub cache under `$HF_HOME` (pre-staged there
   manually or by a recipe's `distribution_config.models.entries` entry) — missing →
   **fails the launch**, printing the exact `hf download … --revision ${GLP_REVISION}` line;
3. verifies sha256 against the published digest — mismatch → fails the launch, naming both
   digests (a partial download or another revision is not a steered serve);
4. stages it to `/cache/runtime/glp/vector.gguf` through a temporary file and a rename, and
   skips the copy when the destination already holds the same bytes. sparkrun keys the
   runtime cache by model@revision, so the 1017, 1214, Mistral and Muse arms never
   share this leaf;
5. hands the directory to the user who owns the cache;
6. logs the source, the size and the digest the serve phase will read.

It never downloads and exports nothing: `WEIGHTLESS_STEER_PATH` is recipe-owned, and a mod
that `setdefault`s a variable the image bakes is a silent no-op.

## Why the boot must fail closed

Upstream's plugin and reader both fail closed on a vector they cannot apply, and an engine
that ignores an unknown steer variable serves the stock model under the steered name with
nothing in the output to say so. Staging is the one point where a missing or wrong file can
still be reported as a launch failure instead of a silent behaviour change.

## When the hub cache has no copy

The 1017 and Muse repositories are access-gated: accept each agreement once per
Hugging Face account, then on each node

```sh
hf download msuiche/DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-27-L11-37-a3.5 \
  glp.deepseek-v41-flash-1017-GLP-27-L11-37-a3.5.gguf \
  --revision b16335ab9c6de1ebc7da4a78cc72b4631a3624ce

hf download msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP \
  muse-glimmer-15-ref-last-L4-51-a09-v3.gguf \
  --revision f362c111c3bc4134f6b05e53a37eb2007817ee7f
```

The mod resolves whatever the hub wrote, so a manual download and the recipe's distribution
entry are the same staging path.

[vector]: https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-27-L11-37-a3.5
[vector-1214]: https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40
[vector-mistral]: https://huggingface.co/msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP
[vector-muse]: https://huggingface.co/msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP
