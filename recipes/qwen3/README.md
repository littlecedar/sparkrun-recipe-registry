# Qwen3 lane — `recipes/qwen3/`

_Brought to you by Little Cedar Group._

Shipped `sparkrun` recipes for the **Qwen3.x** family on NVIDIA DGX Spark (GB10, 128 GB unified
memory), TP=1 unless stated. This README covers **shipped recipes only**: repo ids, sizes, flags, the
non-obvious knobs, and licenses. Everything else — lane state, traps, knob rationale, negative
results, measurement histories, boot receipts, the validation ritual, and the research docs — lives in
[`attic/qwen3/`](../../attic/qwen3/), including the lane's former `AGENTS.md`, and is indexed at the
bottom of this file. The four **Qwen3-VL** embedding/reranking recipes moved to their own lanes on
2026-10-10: [`recipes/embed/`](../embed/README.md) and [`recipes/rerank/`](../rerank/README.md).

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

  - [qwen3.8-27b-nvfp4-dflash2-sglang](#qwen38-27b-nvfp4-dflash2-sglang)
  - [qwen3-coder-next-int4-autoround-vllm](#qwen3-coder-next-int4-autoround-vllm)
  - [qwen3.8-27b-mlx4bit-tensorfold-sglang](#qwen38-27b-mlx4bit-tensorfold-sglang)
  - [zz-daisyrose-27b-bf16-thinking-sglang](#zz-daisyrose-27b-bf16-thinking-sglang)
  - [zz-qwen3.8-27b-pi-adapted-lora-sglang](#zz-qwen38-27b-pi-adapted-lora-sglang)
  - [Flags](#flags)
- [Attic index](#attic-index)

### qwen3.8-27b-nvfp4-dflash2-sglang

| | |
|---|---|
| recipe | `qwen3.8-27b-nvfp4-dflash2-sglang.yaml` |
| runtime / container | SGLang (`lmsysorg/sglang:dev-cu13@sha256:1f2a1a575a425bb9…`, digest-pinned — the tag is rebuilt upstream) |
| model | [RadixArk/Qwen3.8-27B-NVFP4] — NVFP4 quant of `Qwen/Qwen3.8-27B`, 17.6 GB weights, qwen3_5 dense hybrid, image-text-to-text |
| draft | [z-lab/Qwen3.8-27B-DFlash2] — DFLASH2 spec decode, block 8 |
| size / mem / TP | 27B dense (64 layers = 48 GDN + 16 full-attention, no experts); `gpu_memory_utilization: 0.85`; TP=1 and **TP=2 both measured** (2026-10-15): with the shipped fix mounted, `-o tensor_parallel=2` boots and serves on two nodes — decode C1 46.8 / C2 79.2 / C5 117.7 / C10 120.3 t/s, ~+48 %/+46 %/+23 %/+27 % over TP=1 (`bench_a09eb0ce2b85`, receipt `~/benchmarks/qwen3-27b-tp2-20261015/`); the *unfixed* loader cannot boot the model at TP=2 (attic `AGENTS.md` §7, §14); 262,144 ctx declared and **reachable on the shipped chain** (KV pool 497,878 tokens, top rung of the needle probe served as a 256,650-token prompt) |
| flags | 🌲👀 (lcg_favorite, vision) |
| decode C1 | **33.8 t/s** @ d=0, c=1 (block 8, decode-triage) — the arm's historical reference, measured with the weight loader **unfixed** (house battery 37/37) |
| decode ladder | **C1 31.7 ± 3.0 · C2 54.3 ± 4.2 · C5 95.5 ± 6.8 · C10 94.5 ± 4.6 t/s** @ d=0, pp 2048, tg 128, n=5, shipped boot, 2026-10-15 — `bench_017bdc06394d` (a `--fresh` re-measurement: the same bench id also covers the earlier partial-patch probe boot, whose artifacts live in the receipt's `partial-patch-probe/`) |
| decode ladder (re-measure) | **C1 29.6 ± 2.6 · C2 57.4 ± 3.3 · C5 89.5 ± 6.5 · C10 100.9 ± 3.4 t/s** @ d=0, pp 2048, tg 128, n=5, shipped chain, one GB10, 2026-10-17 — `bench_355eee9f476f`, receipt `~/benchmarks/ladders-solo-20261017/` (the index row's C2/C5/C10 quote this boot; the two boots' spread — up to 11 % at C10, the widest cell — sits inside this profile's documented 7–25 % inter-boot noise floor, so neither is "the" number and the row's C1 33.8 stays the arm's **pre-loader-fix** triage reference) |
| decode ladder (2026-11-03) | **C1 31.1 ± 3.2 · C2 56.3 ± 5.8 · C5 82.0 ± 4.3 · C10 99.5 ± 4.1 t/s** @ d=0, pp 2048, tg 128, n=5, shipped chain, one GB10 — campaign re-measure (tp12), standard suite **100**/100 (15/15, tool-eval-bench 2.6.0; deployability 86, responsiveness 55); receipt `~/benchmarks/tp12-20261103/qwen3.8-27b-nvfp4-dflash2-sglang/` (`ladder.json`, `house.json`) |
| suite (2026-10-15) | eval-suite 1.0.1 verdict `ok`: contract ok (served id is the HF repo id, 262,144 ctx); house **37/37**; needle **3/3** at 32k, 131k, and 262k (the top rung is a 256,650-token prompt, i.e. the declared window really is served); hard ARC **93.5 %** (187/200) and GSM8K **96.0 %** (192/200, `finish_reason` stop 198 + length 2, no empty replies); BFCL v3 **87.7 %** (1087/1240) |
| tool score (2026-10-15) | tool-eval-bench v2.6.0, core 15, greedy, 8 turns, sequential: **14 pass, 1 partial (TC-14), 0 fail → score 97** (29/30 points) — `bench_a8fa9f246154` |
| receipt | `~/benchmarks/qwen3-27b-suite-20261015/` on the head — `launch.log`, `provenance.txt`, `summary.json`, `bfcl.json`, `hard/`, `needle-*.json`, `perf-ladder.*`, `teb.*`; SGLang `dev-cu13` image `sha256:c802d7b6…`, checkpoint `319f741c…`, draft `z-lab@50307d4c…`; the tool's own report — the only copy — is `.scratch/qwen3/qwen3-teb-20261015/2026-10-15T12-33-16.178154Z_4e20ee89.md` |
| license | Apache-2.0 (checkpoint and draft) |

Non-obvious knobs (full rationale in [`attic/qwen3/AGENTS.md`](../../attic/qwen3/AGENTS.md) §4):

- **`max_num_seqs: 48` is exactly what the shipped chain grants, but never read the grant from the
  literal.** With the weight-loader fix mounted the mamba/GDN state pool does not clamp it (`K=252` →
  63 slots, so 48 is granted in full); the *same* literal was silently clamped to **40** (`K=161`,
  then `K=163`) on every boot whose loader stranded its device staging buffer, and the recipe's own
  historical figure was **21** (`K=85`) on the 2026-09-19 image. Measured 2026-10-15 across three
  boots of one node; the receipt above carries all three.
- **The shipped mods chain is what makes that grant possible.**
  `@littlecedar/mods/fix-fastsafetensors-tp2-sglang` patches SGLang's fastsafetensors loader in
  place: the device-selection half matters at TP>1, and the staging-buffer-release half frees ~21 GB
  on the target's weight load and ~3.6 GB on the draft's at TP=1 too (41.90 → 20.59 GB, and 7.41 →
  3.78 GB), which is what doubles the KV pool (221,836 → 497,878 tokens). The patch is anchor-checked
  and **fails closed**: a future `dev-cu13` that moves the code aborts the launch with the mod's own
  message rather than silently reverting to the leaky loader.
- **`mamba_ssm_dtype: bfloat16` deliberately overrides the checkpoint's declared float32**: it halves
  the per-slot state size, which is what doubles granted concurrency (21 vs 10 slots on the
  2026-09-19 image; the relative effect is the durable part) and is bit-identical on the state-read
  path. Do not "restore float32 for safety".
- **`mamba_full_memory_ratio: 3.51`** is the high-leverage, context-length-dependent knob; the optimum
  is interior (≈3.6 at 4k, ≈2.3 at 8k, ≈1.2 at 16k) and flipping it is a traffic-shape decision —
  **ask before changing it**. Those optima were measured under the loader that stranded ~21 GB, so
  they have **not** been retuned against the doubled pool: treat the ratio as re-checkable rather
  than settled.
- **`speculative_draft_tokens: 8`** is what the draft was trained for; any other value wins silently.
  `z-lab` and `incoai` drafts are the same weights (same blob), so a draft-provider A/B measures
  nothing — re-confirmed 2026-10-15, where the two repos' draft load lines read the same 7.41 GB
  under the same (unfixed) loader.
- **`kv_cache_dtype: auto`** keeps the checkpoint owning the KV dtype (it resolves to `fp8_e4m3`
  because the checkpoint's `hf_quant_config` says FP8).
- **`chunked_prefill_size: 4096`** is a scheduler token budget, **not** draft length.
- **`served_model_name` is a literal, never `{model}`**: sparkrun rebinds every `{model}` occurrence to
  the prepared snapshot path, so the engine would advertise a `/cache/…` path as its model id.
- A plain-decode control arm exists in the attic for a spec-vs-nospec comparison (12.56 t/s at c=1);
  the pairing rule is in attic `AGENTS.md` §6.
- **`mamba_radix_cache_strategy: extra_buffer_lazy` reuses non-obviously.** `cached_tokens` *grows*
  with repeat visits (a 128-token prefix: 1 absorb → 0, 2 → 64, 3 → 64, 4 → 128), so a warm-up that
  must read stored state has to absorb the prefix several times, and `prefix_caching: true` in a
  benchmark does not mean prefixes are shared on the first pass.
- **`extra_args` is the one-off experimentation escape hatch** (mirrors the qwen4 recipes): appended
  last so argparse lets a repeated flag win, with a quoted empty string as the no-op default.

### qwen3-coder-next-int4-autoround-vllm

| | |
|---|---|
| recipe | `qwen3-coder-next-int4-autoround-vllm.yaml` |
| runtime / container | vLLM (`ghcr.io/spark-arena/dgx-vllm-eugr-nightly@sha256:cc47adc1b210066dca421bdcd7ca6f16680b6579533f348c0d8c072da194cf98` — digest-pinned 2026-10-16, resolved from the boot that produced the ladder below) |
| model | [Intel/Qwen3-Coder-Next-int4-AutoRound] — int4 (group 128) AutoRound quant of `Qwen/Qwen3-Coder-Next` (11.8B, qwen3_next); revision pinned `79c8a6bb…` (literal `--revision=` in the serve line, see the recipe for why) |
| size / mem / TP | `gpu_memory_utilization: 0.85`; TP=1; 262,144 ctx; `load_format: instanttensor`, `max_num_batched_tokens: 8192` |
| flags | 🌲🚀 (fast, lcg_favorite) |
| boot (2026-12-02) | **PASS on `.31`** (solo, TP1): the arm's router fix is now lane-local `mods/fix-qwen3-next-autoround` (vendored from eugr `de7978a` after upstream deleted it in `6dfd7a9`; the mod log confirms `quant_config=quant_config` in `Qwen3NextSparseMoeBlock.__init__`'s `GateLinear` call); ready in **145 s**, one chat completion `200 finish=stop` (`s[::-1]`, 9 tokens, thinking off), watchdog `verdict=healthy unprobeable=0`, stopped clean (`0 containers`); receipt `head:~/benchmarks/qwen3-coder-20261202/` (`verdict.txt`, `watchdog.log`, `request.json`, `launch.log`) |
| decode C1 | **71.7 t/s** @ d0 (σ 0.2, n=5) and 67.8 @ d8k (σ 0.1) — 2.1× the DFlash2 arm, the lane's fastest decode |
| decode ladder (2026-10-16) | **C1 70.4 ± 0.2 · C2 114.0 ± 2.6 · C5 177.1 ± 14.9 · C10 249.5 ± 3.9 t/s** @ d0, pp 2048, tg 128, n=5 — `benchmarking/concurrency-ladder.yaml` on the pinned boot, decode rows read from the `--output` file (`~/benchmarks/pins-20261016/qwen3coder-ladder.{yaml,json}`). C1 here (70.4) vs the 71.7 above is the same shape re-measured on a different boot: 1.8 %, i.e. within inter-boot noise. C5's spread is the wide one. |
| decode ladder (2026-11-03) | **C1 68.0 ± 1.6 · C2 111.2 ± 3.3 · C5 182.6 ± 8.9 · C10 244.1 ± 7.6 t/s** @ d0, pp 2048, tg 128, n=5 — campaign re-measure (tp12, `.30`) on the pinned boot, every cell within ~3 % of the 2026-10-16 row, standard suite **93**/100 (15/15, tool-eval-bench 2.6.0; deployability 92, responsiveness 88); receipt `~/benchmarks/tp12-20261103/qwen3-coder-next-int4-autoround-vllm/` (`ladder.json`, `house.json`) |
| tool score (2026-10-16) | tool-eval-bench **v2.6.0**, core 15, greedy, 8 turns, sequential, thinking enabled: **90/100 (27/30 points), ★★★★★ Excellent** — deployability 89, responsiveness 87 (median turn 0.8 s), error rate 0.0. The report's engine block pins the provenance of the new image digest: **vLLM 0.32.0rc1.dev301+g1ac942555.d20261016** inside `dgx-vllm-eugr-nightly@sha256:cc47adc1…`. Receipt `~/benchmarks/pins-20261016/qwen3coder-tools.{yaml,json}`, `bench_e8e91f06209d`. |
| quality | 36/37 house battery (missing `hard-arith-2`, multi-step arithmetic; the 2026-10-18 suite receipt's number) — the speed/coder arm to the DFlash2 quality reference |
| license | the Intel card declares none and defers to the base model `Qwen/Qwen3-Coder-Next` (**Apache-2.0**) |

**The non-obvious knob — the empty-`content` trap.** With the model's native thinking ON, a short
reply comes back in the **reasoning** channel and `content` stays `null` (the `qwen3` reasoning parser
never sees a closing think tag), which every client that reads `content` sees as an empty reply — the
house battery scored 0/19 + 0/18 on empty strings while `/v1/completions` answered the same prompt
correctly. The recipe therefore ships `--default-chat-template-kwargs '{"enable_thinking": false}'`;
a caller wanting the scratchpad opts back in per request with
`chat_template_kwargs {"enable_thinking": true}`. **Do not measure this lane without that knob** — and
record the `finish_reason` + `reasoning` histogram beside any score.

### qwen3.8-27b-mlx4bit-tensorfold-sglang

| | |
|---|---|
| recipe | `qwen3.8-27b-mlx4bit-tensorfold-sglang.yaml` |
| runtime / engine | the recipe's `runtime: sglang` is only the declaration that makes sparkrun render a `command:` template — the engine is **TensorFold v0.6.0** (its own engine, not SGLang/vLLM) plus five MiaAI-Lab patches, in the digest-pinned public image `ghcr.io/miaai-lab/qwen3.8-27b-dgx-spark-tensorfold@sha256:043d192b…` (patch set `fb91a0019fdc`) |
| model | [TensorFold/Qwen3.8-27B-MLX-4bit] — MLX affine-4-bit weights (~15 GB), 27.4B params, image-text-to-text |
| draft | [z-lab/Qwen3.8-27B-DFlash2] (~3.6 GB), declared so sparkrun stages it; the engine reads it from the node's HF cache |
| size / mem / TP | one DGX Spark, TP=1 (TP=2 is **not expressible** in this recipe — attic `AGENTS.md` §13); 262,144-token window; FP8 KV; image/video input |
| flags | 👀 (vision) |
| decode C1 | **41.3 ± 4.0 t/s** @ d0 and 41.7 ± 2.4 @ 8k (one boot, 2026-10-14 — treat as provisional); house battery **37/37** |
| standard suite (2026-10-17) | ladder @ d0 pp2048 tg128 n=5 — C1 **44.8** (σ 3.5) / C2 57.7 (σ 2.8) / C5 64.4 (σ 2.3) / C10 65.6 (σ 1.3) t/s (`bench_b10e422bb046`; per-request decode falls 44.8 → 16.0, so the aggregate flattens past c5); eval-suite ok on contract/house/needle/hard — house **37/37** (easy 19/19, hard 18/18), needle **3/3** at 32k and 131k (the engine reports no `max_model_len`, so the auto depths stop at 128k), arc **94.0%** / gsm8k **96.5%** (n=200 each); TEB **100** (15/15). Receipt `head:~/benchmarks/qwen3-tf-suite-20261017/` (+ `NOTES.md`); the tool's own TEB report — the only copy — is `.scratch/qwen3/qwen3-tf-teb-20261017/2026-10-17T06-38-50.575970Z_26682a09.md`. The **`tools` (bfcl) leg** first scored at bfcl-eval's 512-token default: **85.7%** (1063/1240) — `simple` 90.5 / `multiple` 93.0 / `parallel` 85.5 / `parallel_multiple` 72.0 / `irrelevance` 83.3 (`head:~/benchmarks/qwen3-tf-tools-20261017/`). Re-measured 2026-10-18 at `--bfcl-max-tokens 4096` (5,754 s): **88.2%** (1094/1240) — `simple` 91.8 / `multiple` 94.0 / `parallel` 92.0 / `parallel_multiple` 83.5 / `irrelevance` 78.3 (`head:~/benchmarks/qwen3-tf-tools4096-20261018/`, `verdict ok`, 0 transport errors, 0 skipped). The budget was the mechanism, not capability: over identical question ids the 4096 leg gains **43** (parallel +13, parallel_multiple +23, simple +5, multiple +2) and loses **12**, each loss an irrelevance question it answered with `finish_reason: tool_calls` where the 512 leg's call list was empty — so 512 under-measured multi-call and over-measured abstention by truncation. |
| license | Apache-2.0 (checkpoint); engine/patches are upstream's, kept under their licenses |

Non-obvious knobs and caveats (details in [`attic/qwen3/AGENTS.md`](../../attic/qwen3/AGENTS.md)
§12–§13):

- **`TENSORFOLD_KV_POOL_GIB` is a launch-time knob, not a recipe value.** Upstream's `KV_POOL_GB=auto`
  is a host-side computation in its `start.sh` (free memory minus ~31 GiB, capped at 78) that a static
  recipe cannot run, so the arm leaves the pool to the engine (caches grow on demand) and you pin it at
  launch with `sparkrun run … -e TENSORFOLD_KV_POOL_GIB=<n>` (the pinned image reads it; the engine
  refuses a pool that does not fit).
- **A trailing `#` comment in `command:` names `--served-model-name`, and must stay.** sparkrun's
  `sglang` shim appends its own `--served-model-name` to any template that declares
  `served_model_name`; TensorFold parses no such flag and the first boot died on
  `unrecognized arguments: --served-model-name`. The helper is a substring test, so the comment skips
  the append and the shell discards it. **Do not "tidy" it away — removing it stops the arm booting.**
- **`model_revision` pins distribution, not serving.** This engine has no revision flag (`{model}`
  reaches it as the prepared snapshot path), so `sparkrun recipe validate --strict` reports
  `unpinned-model-revision`; plain `validate` passes and is the repo's gate. Do not clear it by
  dropping the pin or by adding a flag the engine cannot parse.
- **The drafter's revision sits in the same class.** `speculative_draft_model_revision` pins the
  DFlash2 *download*, and sglang's flag map would emit `--speculative-draft-model-revision`, but this
  arm writes its own `command:` template, so no such flag appears in the rendered command — the
  engine loads the drafter from the pinned cache snapshot. That is the `unpinned-model-revision`-
  adjacent shape again: real for distribution, invisible at the serve line, **not a boot risk**, and
  not something to "fix" by adding a flag to the fold (that fold's terminal `#` comment is
  load-bearing — see above).
- `TORCH_EXTENSIONS_DIR` points at sparkrun's runtime cache so the `sm_121a` kernel compile is paid
  once a node instead of once a boot; `executor_config.entrypoint: ""` clears the image's inherited
  entrypoint. TP=2 needs a launcher shim (the ds4 lane's pattern), not this recipe.
- **Upstream's engine env is preserved as-is**: `TENSORFOLD_NO_UPDATE_CHECK: '1'` (the engine's update
  check writes into `HOME` and calls GitHub), `TENSORFOLD_KV_DTYPE: fp8` (the opt-in FP8 attention
  cache, 32 KiB/token rather than 64), and `TENSORFOLD_MEMORY_RESERVE_GIB: '0'` (a 0 GiB startup
  reserve where TensorFold's own default is a tenth of RAM — raise it if the node is shared).
- **`parallel: 8`** streams decoded together; upstream measures no single-request cost up to 8.

### zz-daisyrose-27b-bf16-thinking-sglang

**Booted 2026-11-22, reproved 2026-12-02** — the `zz-` prefix and the missing index row are the lane
owner's pending rename, not a boot status. The first boot (`.30`, watchdog healthy t=446 s) served
`RadixArk/DaisyRose-27B`, held the thinking contract (634 reasoning chars in `message.reasoning_content`,
zero `content` at the 128-token cap) and answered a raw completion coherently; its C1 was **4.42 t/s at
a 128-token cap**, a reasoning-phase rate, not a finished-answer rate. The 2026-12-02 reprove under the
`1f2a1a57` `dev-cu13` pin (`.31`, healthy t=447 s, engine `0.0.0.dev1+g64f2f82a2`) matched the mod gate's
upstream device form and answered `finish=stop` "arm alive" with 32 reasoning tokens, so the contract
holds on the new pin too. Receipts: `~/benchmarks/campaign-20261122/daisyrose-27b-bf16-thinking-first-boot/run.md`
and `~/benchmarks/fastsafetensors-retry-20261202/zz-daisyrose-27b-bf16-thinking-sglang/`.

| | |
|---|---|
| recipe | `zz-daisyrose-27b-bf16-thinking-sglang.yaml` |
| runtime / container | SGLang (`lmsysorg/sglang:dev-cu13@sha256:1f2a1a575a425bb9…`, digest-pinned — the tag is rebuilt upstream) |
| model | [RadixArk/DaisyRose-27B] — BF16 RL finetune of `Qwen/Qwen3.8-27B`: 55.56 GB over 18 shards (index-complete, 18 mapped, no adapter files), qwen3_5 dense hybrid, image-text-to-text |
| size / mem / TP | one DGX Spark, TP=1, `gpu_memory_utilization: 0.85`; 262,144-token window; bf16 KV (`auto` — this checkpoint carries no `quantization_config`, unlike the NVFP4 sibling) |
| license | Apache-2.0, ungated (checked 2026-11-20) |

- **Engine: SGLang, on the same digest as the shipped NVFP4 arm.** Upstream
  `python/sglang/srt/models/qwen3_5.py` ends in
  `EntryClass = [Qwen3_5MoeForConditionalGeneration, Qwen3_5ForConditionalGeneration]`, and the
  checkpoint's `architectures` is the latter. The discriminator that matters is local: DaisyRose's
  `config.json` is `RadixArk/Qwen3.8-27B-NVFP4`'s **minus `quantization_config`** — same
  `qwen3_5_text` geometry (5120 hidden, 64 layers = 48 GDN + 16 full attention, 4 KV heads × 256
  head_dim, mRoPE 11/11/10, partial rotary 0.25, 262,144 positions, 1 MTP layer), so the arch has
  already been loaded and served on this pinned build. There is no `*.py` in the repo and no
  `trust_remote_code`: SGLang's own `qwen3_5` implementation owns it.
- **Weight math (why one node).** 55.56 GB of BF16 weights against 0.85 × 128 GB ≈ 108.8 GB leaves
  ~48 GB after runtime and CUDA-graph overhead. BF16 KV is 64 KiB/token (16 full-attention layers ×
  2 tensors × 4 KV heads × 256 head_dim × 2 B), so the whole 262,144-token window costs 16 GiB, and
  the GDN state is 75.5 MiB/slot at `mamba_ssm_dtype: bfloat16` (48 linear layers × 48 value heads ×
  128 × 128 × 2 B) → 2.4 GB at 32 slots. TP=2 would buy decode, not fit.
- **The loader fix is not optional here.** `@littlecedar/mods/fix-fastsafetensors-tp2-sglang`
  releases the device staging buffer the loader strands (measured ~21 GB on a 17.6 GB checkpoint);
  at 55.56 GB a stranded buffer of that size leaves no KV pool at all. The mod fails closed if a
  future build moves the code.
- **Inherited, unverified for this checkpoint:** `mamba_ssm_dtype: bfloat16` (halves per-slot state,
  measured bit-identical on the base's state-read path) and `mamba_full_memory_ratio: 3.51` (interior,
  context-length-dependent optimum — ask before changing). No speculation knobs: the DFlash2 draft is
  trained for the base and acceptance against an RL finetune is unmeasured; the checkpoint's own
  `mtp.*` head is the cheaper experiment after the first boot.

**Boot gate.** The arm has booted twice (2026-11-22, 2026-12-02) but neither run produced a ladder, a
needle or a house battery, so the standing gate is unchanged: boot with
`sparkrun run recipes/qwen3/zz-daisyrose-27b-bf16-thinking-sglang.yaml -n <node>`, detach
`tools/boot-watchdog.py`, and keep the receipt under
`~/benchmarks/daisyrose-27b-<date>/` (`launch.log`, `provenance.txt`, ladder, house battery).
Readiness is three facts, not a green log: `/v1/models` advertises `RadixArk/DaisyRose-27B`; a
greedy reply with `enable_thinking: false` is non-empty `content`; a 131k-token needle passes. Then
grep `max_mamba_cache_size` for the granted concurrency. **Falsifiers:** a load-time
`Qwen3_5…`/unknown-config-key error means the pinned build predates this config's keys (fall back to
the `v1.0.0` digest the explore lane pins); a KV pool under ~100k tokens at `0.85` means the staging
buffer was not released; acceptance below ~30 % on the DFlash2 draft would kill the speculation
follow-up, not the arm.

### zz-qwen3.8-27b-pi-adapted-lora-sglang

**PROBE, non-shippable, booted 2026-11-22 and 2026-12-02** — the second 2026-11-22 boot proved the
adapter is applied and that the colon form is the selector: at `max_tokens 1` the base's first-token
logprob was −0.436884 vs −0.419617 for `Qwen/Qwen3.8-27B:qwen38-pi-adapted`, and at 160 greedy tokens
the reasoning text diverged at char 177 (757 vs 740 chars); the earlier byte-identical result was the
bare adapter name, which this build serves from base weights with a 200. The 2026-12-02 boot on the
`1f2a1a57` `dev-cu13` pin (`.31`, launcher rc=0, load_weight 511 s, watchdog healthy t=727 s, engine
`0.0.0.dev1+g64f2f82a2`) returned 200 from `/v1/models` and `/health`, a base chat `finish=stop`
"PONG", and a 200 from the adapter-named chat model with csgmv/shrink/expand LoRA kernels — request-time
load and selection are proven at the API. The discriminator cells are reasoning-phase only (0 `content`
at the cap), so the probe stays non-shippable and no finished-answer cell exists. **The same boot
falsified the ~72 GiB sizing:** the KV pool
granted 155,027 tokens against `--context-length 262,144`, so a full-length request cannot fit at
mem-fraction 0.85. Receipts: `~/benchmarks/campaign-20261122/qwen38-27b-pi-lora-probe-boot/run.md` and
`~/benchmarks/pi-lora-20261202/zz-qwen3.8-27b-pi-adapted-lora-sglang/`.

| | |
|---|---|
| recipe | `zz-qwen3.8-27b-pi-adapted-lora-sglang.yaml` |
| runtime / container | SGLang (`lmsysorg/sglang:dev-cu13@sha256:1f2a1a575a425bb9…`, the sibling NVFP4 arm's digest) |
| model | [Qwen/Qwen3.8-27B] BF16, 18 shards, 55.56 GB (51.75 GiB), revision `37561816…`, apache-2.0 |
| adapter | [harness-hub/Qwen3.8-27B-pi-adapted] — PEFT LoRA, r=32 alpha=64, 637.6 MB, revision `80d05c90…`, apache-2.0, ungated. GRPO/async-GRPO for agent harnesses (pi/harbor/openenv) |
| adapter coverage | MLP gate/up/down in all 64 layers + q/k/v/o in the 16 full-attention layers. The 48 GDN layers carry no adapter weights (`linear_attn.*` is absent from the file) |
| size / mem / TP | 51.75 GiB weights + ~2.5 GiB GDN state at 32 slots + ~1.3 GiB LoRA pool; the pre-boot ~72 GiB estimate (16 GiB KV at 262,144) is **falsified** — the 2026-12-02 boot granted 155,027 KV tokens at mem-fraction 0.85; TP=1; plain decode, no speculative draft |
| served id & adapter selector | base `Qwen/Qwen3.8-27B`; the adapter is advertised as `qwen38-pi-adapted` in `/v1/models` but a bare name does not select it — use `model: "Qwen/Qwen3.8-27B:qwen38-pi-adapted"` or the request body's `lora_path`, or the request is served 200 on base weights |
| flags | none yet (probe) |
| license | Apache-2.0 (base and adapter) |

**Why LoRA and not a merge:** the adapter only touches modules SGLang already wraps for LoRA
(`qkv_proj`, `o_proj`, `gate_up_proj`, `down_proj`), and the GDN projections it never touched are
untouched by a merge either — so request-time LoRA is the same arithmetic for 638 MB instead of a
56 GB staged checkpoint and a merge step. Route evidence: SGLang's qwen3.5 LoRA support landed
2026-04-29 (`c8c1c9261d`), before this image pin; the adapter's B/A shapes match the engine's own
`get_hidden_dim`; `--lora-paths name=path` only **enables** LoRA — the adapter is selected by
`model: "<base>:<name>"` or the request body's `lora_path`, and `/v1/models` advertising the bare
name does not make it a selector, so a bare-name request is accepted 200 on **base** weights
(`srt/entrypoints/openai/serving_base.py:40-72`, `serving_chat.py:1287`, `http_server.py:1939-1953`).
**Adapter staging:** the 2026-12-02 boot loaded it from the shared pool (`snapshots/80d05c90…`); a node
without that snapshot still needs it staged before the boot.

### Flags

🚀 fast (> 50 t/s) · 🌲 lcg_favorite · 👀 vision.

## Attic index

[`attic/qwen3/`](../../attic/qwen3/) holds the lane's frozen record — the former lane guide, the
research docs, the retired arms, and the spec-metrics guard mod. Section numbers (`§N`) were **not**
renumbered on archival, so existing `§N` cites still resolve; the copies are frozen provenance — do
not tidy or re-edit them.

| file | what it holds / what question it answers |
|---|---|
| [`AGENTS.md`](../../attic/qwen3/AGENTS.md) | The lane's durable guide, moved verbatim from `recipes/qwen3/AGENTS.md` on 2026-10-14 with its `§N` numbering intact: the model thesis (§1–2), load-bearing constraints and traps (§3), why each shipped value is what it is (§4), the capacity model and its `depth + pp` divisor (§5), the archived control and its pairing rule (§6), negative results not to re-run (§7), open items (§8), where the evidence lives (§9), the validation ritual (§10), references (§11), and the TensorFold arm's strict-warning/flag-suppression and TP=2 runbook (§12–§13). Read this before touching a recipe here. |
| [`ARMS-MANIFEST.md`](../../attic/qwen3/ARMS-MANIFEST.md) | The archival manifest: which arms left the lane on 2026-10-11, why each was retired, and where its facts now live — the index of last resort when a `§N` cite needs a source. |
| [`QWEN3-MODEL-OPTIMIZATION-WORK.md`](../../attic/qwen3/QWEN3-MODEL-OPTIMIZATION-WORK.md) | Decision record (`WORK §N`): the dense-hybrid bandwidth model, the block 4→8 campaign, the pool/clamp analysis, the mamba pool + dtype threads, negative results, and the open-question queue at archive time. |
| [`DEPTH-COST.md`](../../attic/qwen3/DEPTH-COST.md) | The depth/ratio thread (`DEPTH-COST §12.NN`): the `usable = min(cap, #tokens // (depth + pp))` correction (§12.54), the c=8 vs c=4 depth-cost split, retractions marked inline — read its bottom line before quoting any depth figure. |
| [`SSM-STATE-DTYPE.md`](../../attic/qwen3/SSM-STATE-DTYPE.md) | The bf16-vs-fp32 recurrent-state probes (`SSM §12.NN`), the positive control, and the resolution limits of the claim — the evidence behind the shipped `mamba_ssm_dtype: bfloat16`. |
| [`ANSWERED-QUEUES.md`](../../attic/qwen3/ANSWERED-QUEUES.md) | Every closed question (`AQ item N`) with its verdict, cost, and why the wrong prediction looked right — **search by benchmark profile name before running anything**. |
| [`NOTES.md`](../../attic/qwen3/NOTES.md) | The lane's action-plan snapshot, drift list, and sprawl log at archive time. |
| [`qwen3.8-27b-nvfp4-nospec-control-sglang.yaml`](../../attic/qwen3/qwen3.8-27b-nvfp4-nospec-control-sglang.yaml) | Archived arm: the plain-decode control that supplies the denominator the DFlash2 recipe cannot produce on its own (12.56 t/s at c=1). Copy it back into this lane before a spec-vs-nospec run — pairing rule in `AGENTS.md` §6. |
| [`qwen3.8-27b-nvfp4-dspark-sglang.yaml`](../../attic/qwen3/qwen3.8-27b-nvfp4-dspark-sglang.yaml) | Archived arm: the DSpark draft, measured 2026-10-10 and **not an upgrade** (28.5 vs 33.8 t/s). Nothing here is served by the registry — do not re-add it. |
| [`mods/fix-sglang-spec-metrics-empty-verify/`](../../attic/qwen3/mods/fix-sglang-spec-metrics-empty-verify/) | The spec-metrics guard mod (anchored, idempotent SGLang patch with its own negative-control harness) that served the retired no-spec campaign; no shipped recipe mounts it, and it is the repo's convention exemplar for mod-local guard harnesses. |

What is no longer in `recipes/qwen3/`: the lane's measurement histories, boot receipts, A/B receipts,
quality-battery tables, and per-knob campaign notes — all of that is in the archived `AGENTS.md` and
the docs above. Guard: [`tests/test_qwen3_recipes.py`](../../tests/test_qwen3_recipes.py) covers the
TensorFold arm; the lane's SGLang arms are covered by
[`tests/test_recipe_placeholder_resolution.py`](../../tests/test_recipe_placeholder_resolution.py);
the moved VL recipes are covered by
[`tests/test_qwen3_vl_embeddings.py`](../../tests/test_qwen3_vl_embeddings.py).

<!-- Links -->
[RadixArk/Qwen3.8-27B-NVFP4]: https://huggingface.co/RadixArk/Qwen3.8-27B-NVFP4
[RadixArk/DaisyRose-27B]: https://huggingface.co/RadixArk/DaisyRose-27B
[Qwen/Qwen3.8-27B]: https://huggingface.co/Qwen/Qwen3.8-27B
[harness-hub/Qwen3.8-27B-pi-adapted]: https://huggingface.co/harness-hub/Qwen3.8-27B-pi-adapted
[Intel/Qwen3-Coder-Next-int4-AutoRound]: https://huggingface.co/Intel/Qwen3-Coder-Next-int4-AutoRound
[TensorFold/Qwen3.8-27B-MLX-4bit]: https://huggingface.co/TensorFold/Qwen3.8-27B-MLX-4bit
[z-lab/Qwen3.8-27B-DFlash2]: https://huggingface.co/z-lab/Qwen3.8-27B-DFlash2
