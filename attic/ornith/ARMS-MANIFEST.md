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
