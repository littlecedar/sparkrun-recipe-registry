# `attic/ornith/` — archived Ornith recipes

**What this is.** Arms retired from `recipes/ornith/`, kept **tracked** as provenance: a `bench_*` id
and a receipt path stay resolvable after the shipped row leaves. The lane guide, constraints and
measurement histories are in [`AGENTS.md`](AGENTS.md); this manifest records the retirements.

## Pool-cap retirement (2026-12-15)

Frozen ranked list `retire-949b4908.json` (`tools/retire-select.py --json --now 2026-12-15T00:00:00Z
--base 949b4908`), retired under the 20 TB pool cap. Each line is the ranked-list row — rank · score
· newest evidence · verdict · model GB · family — and the model's disposition.

- `recipes/ornith/zz-cyankiwi-ornith-1.5-122b-awq-int4-dflash2-sglang.yaml` — #1 · 70.3 · 2026-12-01 · verdict failed · 85.4 GB · Ornith-1.5-122B. The quant-family control (AWQ INT4 + DFlash2, boot failed three times on the `384 vs 32` loader mismatch). Model `cyankiwi/Ornith-1.5-122B-AWQ-INT4` **retained**: cited in `recipes/ornith/README.md` (the 122B survey tables) and `tests/test_retire_select.py`.
- `recipes/ornith/zz-ornith-1.5-122b-ud-q3k-xl-llamacpp.yaml` — #4 · 59.4 · 2026-11-30 · verdict none · 908.8 GB · Ornith-1.5-122B. The GGUF route for the 122B (UD-Q3_K_XL). Model `unsloth/Ornith-1.5-122B-GGUF` **retained**: cited in `recipes/ornith/README.md`, `tests/test_retire_select.py` and `tools/retire-select.py`.

## Ornith 122B lane consolidation (2026-12-16)

Shipped `recipes/ornith/zz-ornith-1.5-122b-nvfp4-mtp-vllm.yaml` as `recipes/ornith/ornith-1.5-122b-nvfp4-mtp-vllm.yaml` — the best measured 122B arm (paired C1 38.8 / C10 81.2 t/s, campaign re-measure 37.40 / 83.05, accept len 2.43–2.60, suite 97/100, house 36/37; boot PASS on the pinned nightly 2026-12-02). The other four 122B arms retired; all four were on the ranked list at base `74b01815` (`tools/retire-select.py --json --now 2026-12-16T05:12:55Z --base 74b01815`).

- `recipes/ornith/zz-ornith-1.5-122b-nvfp4-vllm.yaml` — #4 · 47.4 · 2026-12-02 · verdict unknown · 0.0 GB · Ornith-1.5-122B. Plain vLLM control: C1 27.11 / C10 73.91 t/s, house 37/37; the shipped MTP arm beats it on every ladder rung. Model `ornith-ai/Ornith-1.5-122B-NVFP4` **retained**: served by the shipped arm.
- `recipes/ornith/zz-ornith-1.5-122b-nvfp4-sglang.yaml` — #8 · 45.5 · 2026-12-01 · verdict unknown · 0.0 GB · Ornith-1.5-122B. SGLang no-drafter baseline: C1 28.95 / C10 48.97 t/s. Model **retained**: served by the shipped arm.
- `recipes/ornith/zz-ornith-1.5-122b-nvfp4-nospec-sglang.yaml` — #7 · 45.5 · 2026-12-01 · verdict unknown · 0.0 GB · Ornith-1.5-122B. Matched-window no-drafter control: C1 29.27 / C10 49.10 t/s. Model **retained**: served by the shipped arm.
- `recipes/ornith/zz-ornith-1.5-122b-nvfp4-dflash2-sglang.yaml` — #6 · 45.5 · 2026-12-01 · verdict unknown · 0.0 GB · Ornith-1.5-122B. DFlash2 d4: C1 37.7 / C2 55.3 / C5 54.2 / C10 48.9 t/s, accept len > 1; route verdict falsified (C1 < 45), retired. Drafter `incoai/Ornith-1.5-122B-DFlash2` **retired from the shipped tree**: cited in `recipes/ornith/README.md` and this directory.

## Retirement batch `retire-abac56e6a401` (2026-12-21)

Operator-selected retirement batch `retire-abac56e6a401`; each line is the authoritative ranked row (score · evidence · verdict · model GB · family) and the batch provenance.

- `recipes/ornith/littlecedar-ornith-1.5-397b-nvfp4-mtp-graft-vllm.yaml` → `attic/ornith/littlecedar-ornith-1.5-397b-nvfp4-mtp-graft-vllm.yaml` — 31.3 · 2026-12-02T00:00:00Z · verdict unknown · 0.0 GB · Ornith-1.5-397B. Retired 2026-12-21 in batch `retire-abac56e6a401`.
