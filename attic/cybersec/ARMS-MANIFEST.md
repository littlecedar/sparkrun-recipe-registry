# `attic/cybersec/` — archived Cybersec recipes

**What this is.** Arms retired from `recipes/cybersec/`, kept **tracked** as provenance: a `bench_*`
id and a receipt path stay resolvable after the shipped row leaves. The lane guide is
[`AGENTS.md`](AGENTS.md); this manifest records the retirements.

## Pool-cap retirement (2026-12-15)

Frozen ranked list `retire-949b4908.json` (`tools/retire-select.py --json --now 2026-12-15T00:00:00Z
--base 949b4908`), retired under the 20 TB pool cap. Each line is the ranked-list row — rank · score
· newest evidence · verdict · model GB · family — and the model's disposition.

- `recipes/cybersec/zz-devsecllm-ornith-1.5-122b-nvfp4-ablated-dflash2-sglang.yaml` — #5 · 58.8 · 2026-12-10 · verdict unknown · 77.7 GB · Ornith-1.5-122B. The eval-only abliterated 122B NVFP4 export with its DFlash2 drafter (boot PASS on the `v1.0.0` pin, acceptance 0.62–0.64). Model `devsecllm/Ornith-1.5-122B-NVFP4-ablated` **retained**: the five-directory reference scan is empty, but `recipes/cybersec/README.md` and `recipes/ornith/README.md` still cite it, and the AGENTS.md deletion rule bars a delete while any shipped-tree reference remains.

## Retirement batch `retire-abac56e6a401` (2026-12-21)

Operator-selected retirement batch `retire-abac56e6a401`; each line is the authoritative ranked row (score · evidence · verdict · model GB · family) and the batch provenance.

- `recipes/cybersec/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang.yaml` → `attic/cybersec/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang.yaml` — 41.3 · 2026-12-16T20:35:02Z · verdict healthy · 0.0 GB · DeepSeek-V4.1-Flash. Retired 2026-12-21 in batch `retire-abac56e6a401`.
- `recipes/cybersec/qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang.yaml` → `attic/cybersec/qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang.yaml` — 35.3 · 2026-12-02T00:00:00Z · verdict healthy · 0.0 GB · Qwen3.8-27B. Retired 2026-12-21 in batch `retire-abac56e6a401`.
- `recipes/cybersec/qwen3.8-flash-next-uncensored-nvfp4-sglang.yaml` → `attic/cybersec/qwen3.8-flash-next-uncensored-nvfp4-sglang.yaml` — 44.2 · 2026-12-14T10:02:40.182462Z · verdict failed · 0.0 GB · Qwen3.8-Flash-Next. Retired 2026-12-21 in batch `retire-abac56e6a401`.
- `recipes/cybersec/qwen3.8-flash-next-uncensored-nvfp4-vllm.yaml` → `attic/cybersec/qwen3.8-flash-next-uncensored-nvfp4-vllm.yaml` — 44.2 · 2026-12-14T10:01:48.199205Z · verdict failed · 0.0 GB · Qwen3.8-Flash-Next. Retired 2026-12-21 in batch `retire-abac56e6a401`.
