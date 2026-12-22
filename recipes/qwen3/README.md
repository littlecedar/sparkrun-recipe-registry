# Qwen3 lane — `recipes/qwen3/`

_Brought to you by Little Cedar Group._

**No shipped `sparkrun` recipes remain in this lane.** Both remaining arms —
`qwen3-coder-next-int4-autoround-vllm.yaml` and `zz-daisyrose-27b-bf16-thinking-sglang.yaml` — were
retired to the attic on **2026-12-21** in operator-selected batch `retire-abac56e6a401` (lane note
`Retiring qwen3 lane`), leaving `recipes/qwen3/` with the lane-local `mods/` tree only. Everything
else — lane state, traps, knob rationale, negative results, measurement histories, boot receipts,
the validation ritual, and the research docs — lives in [`attic/qwen3/`](../../attic/qwen3/),
including the lane's former `AGENTS.md`, and is indexed below. The four **Qwen3-VL**
embedding/reranking recipes moved to their own lanes on 2026-10-10 and merged into
[`recipes/rag/`](../rag/README.md) on 2026-12-15.

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [Attic index](#attic-index)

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
| [`qwen3-coder-next-int4-autoround-vllm.yaml`](../../attic/qwen3/qwen3-coder-next-int4-autoround-vllm.yaml) | Archived arm (retired 2026-12-21 in batch `retire-abac56e6a401`, operator note `Retiring qwen3 lane`): the Qwen3-Coder-Next int4 AutoRound vLLM arm; score 31.2, verdict unknown. |
| [`zz-daisyrose-27b-bf16-thinking-sglang.yaml`](../../attic/qwen3/zz-daisyrose-27b-bf16-thinking-sglang.yaml) | Archived arm (retired 2026-12-21 in batch `retire-abac56e6a401`, operator note `Retiring qwen3 lane`): the DaisyRose-27B BF16 thinking SGLang arm; score 39.0, verdict unknown. |

What is no longer in `recipes/qwen3/`: the lane's measurement histories, boot receipts, A/B receipts,
quality-battery tables, and per-knob campaign notes — all of that is in the archived `AGENTS.md` and
the docs above. Guard: [`attic/qwen3/test_qwen3_recipes.py`](../../attic/qwen3/test_qwen3_recipes.py) covers the
TensorFold arm; the lane's SGLang arms are covered by
[`tests/test_recipe_placeholder_resolution.py`](../../tests/test_recipe_placeholder_resolution.py);
the moved VL recipes are covered by
[`tests/test_qwen3_vl_embeddings.py`](../../tests/test_qwen3_vl_embeddings.py).

<!-- Links -->
[RadixArk/DaisyRose-27B]: https://huggingface.co/RadixArk/DaisyRose-27B
[harness-hub/Qwen3.8-27B-pi-adapted]: https://huggingface.co/harness-hub/Qwen3.8-27B-pi-adapted
[Intel/Qwen3-Coder-Next-int4-AutoRound]: https://huggingface.co/Intel/Qwen3-Coder-Next-int4-AutoRound
[z-lab/Qwen3.8-27B-DFlash2]: https://huggingface.co/z-lab/Qwen3.8-27B-DFlash2
