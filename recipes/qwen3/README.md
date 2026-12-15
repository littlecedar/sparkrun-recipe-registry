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

  - [qwen3-coder-next-int4-autoround-vllm](#qwen3-coder-next-int4-autoround-vllm)
  - [zz-daisyrose-27b-bf16-thinking-sglang](#zz-daisyrose-27b-bf16-thinking-sglang)
  - [Flags](#flags)
- [Attic index](#attic-index)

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
| [`qwen3.8-27b-nvfp4-dflash2-sglang.yaml`](../../attic/qwen3/qwen3.8-27b-nvfp4-dflash2-sglang.yaml) | Archived arm (retired 2026-12-15 under the 20 TB pool cap, frozen ranked list `retire-949b4908.json`): the 27B NVFP4 DFlash2 arm, ranked #8 (score 50.2, 21.9 GB). |
| [`qwen3.8-27b-mlx4bit-tensorfold-sglang.yaml`](../../attic/qwen3/qwen3.8-27b-mlx4bit-tensorfold-sglang.yaml) | Archived arm (retired 2026-12-15 under the 20 TB pool cap, frozen ranked list `retire-949b4908.json`): the TensorFold MLX-4bit arm, ranked #3 (score 59.5, 16.1 GB). |
| [`zz-qwen3.8-27b-pi-adapted-lora-sglang.yaml`](../../attic/qwen3/zz-qwen3.8-27b-pi-adapted-lora-sglang.yaml) | Archived arm (retired 2026-12-15 under the 20 TB pool cap, frozen ranked list `retire-949b4908.json`): the BF16 base + pi-adapted LoRA probe, ranked #2 (score 62.2, 55.6 GB). |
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
