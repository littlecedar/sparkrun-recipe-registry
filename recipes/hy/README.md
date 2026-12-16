# Hy lane

Recipes for the **Hy** family from Tencent on NVIDIA DGX Spark (GB10, sm_121): the shipped
**Hy-MT3-30B-A3B** translation arm, its BF16 vLLM sibling, and the **Hy4-flash** 220B multimodal
MoE probes. The lane was split out of [`recipes/explore/`](../explore/) on 2026-12-16; hy-mt3's
Q4_K_M arm was its first recipe (2026-12-05), and the Hy-MT3 BF16 route, the two Hy4-flash arms
and the llama.cpp engine-bump vehicle joined it here.

## Contents

- [Arms](#arms)
- [hy-mt3-30b-a3b-q4km-llamacpp](#hy-mt3-30b-a3b-q4km-llamacpp)
- [hy-mt3-30b-a3b-bf16-translation-vllm](#hy-mt3-30b-a3b-bf16-translation-vllm)
- [zz-hy4-flash-220b-bf16-thinking-tools-vllm](#zz-hy4-flash-220b-bf16-thinking-tools-vllm)
- [zz-hy4-flash-220b-nvfp4-tp2-vllm](#zz-hy4-flash-220b-nvfp4-tp2-vllm)
- [zz-llamacpp-cuda135-engine-bump](#zz-llamacpp-cuda135-engine-bump)

## Arms

| Recipe | Engine | Nodes | Status | Size / memory | Flags | Model Cards |
|---|---|---|---|---|---|---|
| `hy-mt3-30b-a3b-q4km-llamacpp.yaml` | llama.cpp | 1 (TP=1) | shipped, measured 2026-12-05 (`rcpt-47e1556221df`) | 19.50 GB Q4_K_M; unified 32,768 KV | ✨🚀 | [Model][tencent/Hy-MT3-30B-A3B-GGUF] |
| `hy-mt3-30b-a3b-bf16-translation-vllm.yaml` | vLLM 0.35.0 | 1 (TP=1) | authored, not booted | 30B BF16; 32,768 window, util 0.78 | — | [Model][tencent/Hy-MT3-30B-A3B] |
| `zz-hy4-flash-220b-bf16-thinking-tools-vllm.yaml` | vLLM `hy4-flash` image | 4 (TP=4) | authored 2026-11-20, never booted | 410.29 GiB BF16 | 🧠🔧🚚 | [Model][tencent/Hy4-flash] |
| `zz-hy4-flash-220b-nvfp4-tp2-vllm.yaml` | vLLM `hy4-flash` image + [`mods/hy4-sm121-patch`](mods/hy4-sm121-patch/README.md) | 2 (TP=2, expert parallel) | boot-verified 2026-11-20; ladder + house 37/37 + needle 3/3 | 153.36 GiB NVFP4 | 🧠🔧🚚 | [Model][atakans/Hy4-flash-NVFP4] |
| `zz-llamacpp-cuda135-engine-bump.yaml` | llama.cpp | 1 (TP=1) | probe, not shippable — standing engine-bump boot vehicle | 19.50 GB Q4_K_M | — | [Model][tencent/Hy-MT3-30B-A3B-GGUF] |

Flags are defined in [Recipe Flags](../../README.md#recipe-flags); `zz-` marks a trial probe and no
flag is a measured capability claim beyond the boot. The Hy4-flash NVFP4 arm's lane-local patch mod
is [`mods/hy4-sm121-patch`](mods/hy4-sm121-patch/README.md).

## [hy-mt3-30b-a3b-q4km-llamacpp](hy-mt3-30b-a3b-q4km-llamacpp.yaml)

**The one shipped arm.** Measurement receipt `rcpt-47e1556221df` (2026-12-05): one DGX Spark,
resident llama.cpp image, Q4_K_M GGUF at revision `f42e858`. Ladder cells are d0 / pp 2048 / tg 128,
n=5, reporting decode t/s: C1 58.6, C2 73.8, C5 87.0, C10 95.7. Boot healthy, OOM verdict clean.
Quality battery: contract 2/2, needle 2/2 (2k and 8k), hard 1/2, house 2/4, bfcl 0/2 with empty
completions — a translation-tuned 30B-A3B, so tool-calling and reasoning flags are omitted. The three
preceding runs on this recipe produced no usable ladder; the cells above are the first measured
decode-phase run.

## [hy-mt3-30b-a3b-bf16-translation-vllm](hy-mt3-30b-a3b-bf16-translation-vllm.yaml)

vLLM 0.35.0 · **1 node (TP=1)** · **authored, not booted.** The BF16 route for the same Hy-MT3
checkpoint: `HYV3ForCausalLM` landed in vLLM 0.35.0, so the recipe pins that release (`sha256:626d4b15…`).
No measured ladder exists. Served at a 32,768-token window with `max_num_seqs: 10`,
`gpu_memory_utilization: 0.78`, `--tool-call-parser hy_v3` (the bfcl axis sends `tool_choice: auto`;
the translation model emits no tool call), and the metrics flags every vLLM arm carries. The Q4_K_M
llama.cpp route above is the measured arm; this is the second engine route, not that arm.

## [zz-hy4-flash-220b-bf16-thinking-tools-vllm](zz-hy4-flash-220b-bf16-thinking-tools-vllm.yaml)

**Authored 2026-11-20, never booted.** Tencent Hunyuan Hy4 Flash, the 2026-11-20 open-weight release:
220B total / 12B active multimodal MoE — 42 layers (1 dense + 41 LatentMoE, 512 routed experts of which
16 fire, 1 shared), hybrid attention (12 sparse IndexPool + 30 sliding-window-512 layers, MLA with
`kv_lora_rank` 512), 63.4B parameters of Engram n-gram tables in layers 1/11/21/31, SigLIP2-So400m
vision tower (0.43B), a 5-layer DFly draft head (0.85B), 120,832 vocab, 1,048,576 positions,
`hy_v4_flash` / `HYV4FlashForConditionalGeneration`, bf16, `gated: false`, revision `b2498eba…`.

**Fit — four nodes, and only just.** 148 shards measure **440,521,065,214 B = 410.29 GiB**. At TP=4
that is 102.57 GiB of weights per rank against a 109.52 GiB budget (0.90 × 121.69 GiB measured
device); after ~3.05 GiB activation/CUDA-graph overhead and ~1.58 GiB of draft head, **~2.32 GiB
remains for KV ≈ 51k tokens**. TP=2/TP=1 do not fit; TP=8 is past the six-node fleet and TP must divide
32 heads, so 4 is the only shape. The card's 1M context (45.09 GiB of KV) is unreachable here. Engram
host-offload is a null lever on GB10's unified pool. The FP8 sibling (`tencent/Hy4-flash-FP8`,
267.36 GiB) is the cell that would breathe — not authored.

**Engine — model-specific image.** Upstream vLLM main carries `vllm/models/hy_v4_flash/` and
`recipes/models/tencent/Hy4-flash.yaml`; SGLang and transformers have no support. The fleet's pinned
vLLM build is three months too old, so the arm pins `vllm/vllm-openai:hy4-flash@sha256:6b645bfb…`
(arm64 child `sha256:5e2c1bad…`) with the vendor's shape: `--attention-backend FLASHMLA_SPARSE`,
`--speculative-config {"num_speculative_tokens":5,"method":"dfly"}`, `--tool-call-parser hy_v4
--reasoning-parser hy_v4`, 8192 context / 4 sequences / one image per prompt. Engine support is
inferred from upstream main plus the vendor recipe, not read out of the image filesystem — the first
boot is also the engine test. `instrumented: false`.

**Boot gate.** A quartet means `.31`–`.34`, which carry the production ds4 serve; this arm waits for
an owner-declared TP4 window with the ring free. Then stage 410.29 GiB in the pool, carry the image to
all four ranks with the same arm64 child id, and boot. `readiness.inference: false`.

**License — settled (`#86`): the terms do not apply to our use, not a lane decision.** Tencent Hy
License 1.0: Apache-2.0 plus §10 MaaS terms (§10.2 revenue > US$50M or > 100M MAU → separate written
license; §10.3 internal-use exemption; §6 trademarks; §4(c) attribution; derivatives include
quantized/pruned/merged weights). The owner ruled on 2026-11-20 that the license terms do not apply to
our use case, so the license no longer blocks; the `zz-` prefix stands until a measured boot, not for
license reasons.

## [zz-hy4-flash-220b-nvfp4-tp2-vllm](zz-hy4-flash-220b-nvfp4-tp2-vllm.yaml)

**Boot-verified 2026-11-20 on `.30`+`.35`; receipt `~/benchmarks/hy4-nvfp4-tp2-20261120/`.** Tencent Hunyuan Hy4 Flash in the house 4-bit class:
`atakans/Hy4-flash-NVFP4` @ `30f201ac` is a ModelOpt build — routed experts NVFP4 (0.66 % mean weight
error on every quantized tensor, 1.7× less than the vendor's SPARK-4Bit GGUF), attention projections
and Engram n-gram tables FP8, everything else BF16 — at **164,691,130,443 B = 153.36 GiB**, against
410.29 GiB for the BF16 sibling.

**Fit — two nodes, not four.** TP=2 puts **76.68 GiB of weights per rank** against a 103.44 GiB
budget (0.85 × 121.69 GiB), leaving room for the 6G KV pool (upstream counts ~578k tokens, so four
262k sessions do not co-reside) plus engine overhead. `--enable-expert-parallel` is required: without
it each rank holds all 41 MoE layers' experts and the boot OOMs. `max_model_len` 262,144, 4 sequences,
8192 batched tokens, DFly k=5, `hy_v4` reasoning/tool parsers.

**Image — the vendor image plus a six-file patch mod.** No atakann container is published (`ghcr.io`
answers 404 for the package and the Docker Hub user has no repositories), so the recipe pins the same
`vllm/vllm-openai:hy4-flash@sha256:6b645bfb…` manifest the BF16 arm uses (arm64 child
`sha256:5e2c1bad…`) and `mods/hy4-sm121-patch` stages six MIT-licensed files from
`atakann/dgx-spark-recipes` @ `e764efa3` into the vLLM tree at pre-exec: the SM120 sparse-MLA sink
path for the sparse layers, the sliding-window layers and the DFly drafter, `fp8_ds_mla` KV on
sliding-window MLA, and ModelOpt NVFP4 expert loading. The mod checks every engine anchor and the
vendored digests before writing, then compiles each staged file in-process; `CUTE_DSL_ARCH=sm_121a`
and the spawn worker method live in the recipe's `env:`.

**The upstream author measured it on the same hardware, 2026-11-18:** ready **~9.7 min** after a
2.5 min setup with the model in cache, **12.8 GiB lowest free**, JSON 38.3 / code 36.5 / rewrite 36.1
/ explain 25.0 / story 17.3 t/s, prefill 1,110 t/s at 4K and 1,461 at 32K, 15 t/s without the drafter.
Quality cells were unmeasured when that note was written; the 2026-11-20 house battery below reads
37/37. License is Tencent Hy License 1.0, the same class as the
BF16 arm and covered by the `#86` ruling; boot-verified 2026-11-20 (two passes); the `zz-` prefix now
stands until a promotion decision, not for lack of evidence. This shape is
why the BF16 quartet arm does not need a window for throughput.

**Launch — two facts a bare `sparkrun run` does not carry.** The vendor image declares
`ENTRYPOINT ["vllm","serve"]`, which would consume sparkrun's launcher rather than run it, so the
recipe sets `executor_config: entrypoint: ""`. The head's `~/.cache/huggingface` is a symlink to
`/mnt/beegfs/huggingface`, so the prepared model path resolved to the pool realpath, which sits
outside the mounted cache and the launch refused with "prepared model is not visible through the
workload mounts"; the WOPR profile now carries `cache_dir: /mnt/beegfs/huggingface`
(`sparkrun cluster update WOPR --cache-dir /mnt/beegfs/huggingface`, previous file kept as
`WOPR.yaml.bak-hy4-poolcache-20261120`), and that field only reaches a launch that names the
cluster. Launch as `sparkrun run <recipe> --cluster WOPR -H .30,.35`: a bare `-H`
builds an anonymous cluster with the node-local default and refuses the same way. Measured boot
(2026-11-20, task `261430353ba2889a_9e41b9e252af`): ready **17 m 36 s** after container start
(engine init 491.66 s — fp4_gemm autotune plus flashinfer JIT on a cold tuning cache),
`GPU KV cache size: 578,345 tokens` = 2.21× at 262,144, expert parallel 256/512 experts per rank,
`fp8_ds_mla` KV on the SM120 sparse-MLA backend.

**Smoke, thinking on (2026-11-20, raw responses beside the receipt).** `/v1/chat/completions` answered
200 — 439 completion tokens with **387 of them reasoning** (`message.reasoning` 1,735 chars,
`content` 243 chars, `finish=stop`) — and the tool request came back `finish_reason=tool_calls` with
`get_weather` arguments `{"city": "Berlin", "unit": "c"}`. One 128-token generation took **4.72 s
end-to-end = 27.1 t/s** (streamed: TTFT 0.26 s, 128 tokens in 5.41 s); it spent the whole budget in
reasoning (`finish=length`), so that is the thinking-mode decode rate, not a content-only one.

**Second pass, 2026-11-20 (task `261430353ba2889a_ca3e8230d061`): the ladder, the 37-case battery and
the recipe fix proven.** Launched with `--cluster WOPR -H .30,.35` and **no** `-o entrypoint` — the
recipe's own `executor_config` carried the fix and the launch was accepted first time. Ready ~9.5 min
after start (the flashinfer autotune cache from the first boot was warm, against 17 m 36 s cold).
Ladder (5 runs/cell, depth 0, pp 2048 / tg 128): c1 **1232.7 / 22.6**, c2 **1292.1 / 35.4**, c5
**691.8 / 32.7**, c10 **704.5 / 38.6** t/s, ttfr 1680 / 3006 / 6831 / 14353 ms. House battery
**37/37** (EASY 19/19, HARD 18/18) in 1 m 45 s — the only perfect battery of the seven — and a tool
round trip returned `get_weather {"city":"Berlin"}` with 57 completion tokens (41 reasoning) in 2.14 s.
Lease `session:t34-hy4-pair:zz-hy4-flash-220b-nvfp4-tp2-vllm:1795203993` was taken for the pair and
released after teardown; 0 containers on both nodes after.

**Third pass, 2026-11-20 (thread t1) — the needle at the served window.** Receipt
`head:~/benchmarks/tp2-depth-20261120/hy4-nvfp4-tp2/`. Task `261430353ba2889a_267940f87e81` (node_0 `.30`,
node_1 `.35`), ready 7 m 24 s after launch on warm autotune caches, `tencent/Hy4-flash` at
`max_model_len` 262,144; the pair lease `session:t1-depth:…:1795221101` was held across the boot and released
after teardown. `tools/needle-haystack.py --context-length 262144 --depths 10,50,100 --max-tokens 1024` reads
**3/3 PASS** — depth 10 % at 256,659 prompt tokens in 246.2 s, 50 % at 256,577 in 221.1 s, 100 % at 257,002 in
302.0 s, 14 m 30 s wall. The 1024-token completion budget is 16× the tool's 64-token default, which is what
keeps a thinking arm from spending the budget inside the think block; the watchdog held `unprobeable=0` with
`mem_avail` 13.3–13.8 % against earlyoom's 4 % line throughout. This is the last unmeasured cell on the arm.

## [zz-llamacpp-cuda135-engine-bump](zz-llamacpp-cuda135-engine-bump.yaml)

**Probe, not shippable — the llama.cpp engine-bump boot vehicle.** Same model, revision, defaults and
command as the shipped `hy-mt3-30b-a3b-q4km-llamacpp` arm; only `container:` moves, to the
`upstream-b80ec40-20261210` build (2026-12-08 CUDA 13.5.0 rebuild; the shipped arm carries the
`upstream-b80ec40-20261208` digest). One chat completion decides the image.

**llama.cpp CUDA 13.5 engine digest re-resolution (2026-12-12).** Before consolidation, the
`upstream-b80ec40` tag re-resolved `sha256:54a20333…` →
`sha256:c6eddf71…` with the same upstream build and model revision (`36707287…`), so this is an
engine digest re-pin, not a new arm. The two builds now live in
`ghcr.io/littlecedar/littlecedar-llamacpp` as `upstream-b80ec40-20261208` (`54a20333…`) and
`upstream-b80ec40-20261210` (`c6eddf71…`). The `zz-llamacpp-cuda135-engine-bump` recipe is the standing boot vehicle and mirrors the shipped `hy-mt3-30b-a3b-q4km-llamacpp` arm's launch shape; the hy-mt3 row's cells are unchanged. ABBA pair on one node (a1/b1/b2/a2, two legs per side; 2 requests at c1 and 8 at c4, decision-lane d1-Omni-2B instrument): the candidate measured **C1 39.13 / C4 50.93 req/s** against the baseline's **36.71 / 51.55** — C1 **+6.6%** (outside the 5% band, favorable), C4 **−1.2%** (inside), per-cell accuracy **1.0** with 0 failed requests, both boots healthy and `oom_verdict: clean`, candidate TTR **13.3 s** (baseline TTR not captured). A separate candidate leg on another node read 43.72 / 52.51 req/s, consistent in direction but not part of the pair. No eval quality axes apply on this instrument. Receipts `rcpt-dce570310900` (baseline), `rcpt-ebb6af895eed` (paired candidate), `rcpt-7c4c4ce828bc` (second-node leg).

<!-- Links -->
[tencent/Hy-MT3-30B-A3B-GGUF]: https://huggingface.co/tencent/Hy-MT3-30B-A3B-GGUF
[tencent/Hy-MT3-30B-A3B]: https://huggingface.co/tencent/Hy-MT3-30B-A3B
[tencent/Hy4-flash]: https://huggingface.co/tencent/Hy4-flash
[atakans/Hy4-flash-NVFP4]: https://huggingface.co/atakans/Hy4-flash-NVFP4
