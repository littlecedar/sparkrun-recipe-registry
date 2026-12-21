# `attic/cybersec/` — archived Cybersec recipes

**What this is.** Arms retired from `recipes/cybersec/`, kept **tracked** as provenance: a `bench_*`
id and a receipt path stay resolvable after the shipped row leaves. The lane guide is
[`AGENTS.md`](AGENTS.md); this manifest records the retirements.

## Pool-cap retirement (2026-12-15)

Frozen ranked list `retire-949b4908.json` (`tools/retire-select.py --json --now 2026-12-15T00:00:00Z
--base 949b4908`), retired under the 20 TB pool cap. Each line is the ranked-list row — rank · score
· newest evidence · verdict · model GB · family — and the model's disposition.

- `recipes/cybersec/zz-devsecllm-ornith-1.5-122b-nvfp4-ablated-dflash2-sglang.yaml` — #5 · 58.8 · 2026-12-10 · verdict unknown · 77.7 GB · Ornith-1.5-122B. The eval-only abliterated 122B NVFP4 export with its DFlash2 drafter (boot PASS on the `v1.0.0` pin, acceptance 0.62–0.64). Model `devsecllm/Ornith-1.5-122B-NVFP4-ablated` **retained**: the five-directory reference scan is empty, but `recipes/cybersec/README.md` and `recipes/ornith/README.md` still cite it, and the AGENTS.md deletion rule bars a delete while any shipped-tree reference remains.

## Recipe-conservation retirement (2026-12-21)

Ranked list from `tools/retire-select.py --json --now 2026-12-21T14:35:15Z --base bcf203aa`
(retired under the recipe-conservation gate for PR #743). Each line is the ranked-list row —
rank · score · newest evidence · verdict · model GB · family — and the model's disposition.

- `recipes/cybersec/qwen3.8-flash-next-uncensored-nvfp4-vllm.yaml` — #12 · 44.2 · 2026-12-14 · verdict failed · 0.0 GB · Qwen3.8-Flash-Next. vLLM's `ModelConfig` rejects the export's `layer_types` (`qwen_sparse_attention`) before any weight is read (receipts `~/benchmarks/tp12-20261104/qwen3.8-flash-next-uncensored-nvfp4-vllm/`). Model `orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4` **retained**: sibling `recipes/cybersec/qwen3.8-flash-next-uncensored-nvfp4-sglang.yaml` still ships it.
