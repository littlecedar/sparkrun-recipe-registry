# `attic/decision/` — archived Decision recipes

**What this is.** Arms retired from `recipes/decision/`, kept **tracked** as provenance: a boot
verdict, accuracy number and receipt path stay resolvable after the shipped row leaves. The lane
guide and research notes are in [`AGENTS.md`](AGENTS.md) and
[`DECISION-MODELS-RESEARCH.md`](DECISION-MODELS-RESEARCH.md); this manifest records the retirements.

## Operator selection (2026-12-16)

Operator instruction (ViBoard thread t155): keep the best small, medium and large decision models
plus the unique `timestral-209m-forecast-cpu`, and retire the rest. Kept: `clef-flash-decision-sglang`
(medium), `sol-2b-decision2-gguf-llamacpp` (small), `jev-27b-decision-vllm` (large) and
`timestral-209m-forecast-cpu`. The two Liquid d1 recipes stay in the lane until the separate liquidai
lane move lands.

- `recipes/decision/jev-9b-decision-vllm.yaml` → `attic/decision/jev-9b-decision-vllm.yaml` —
  9B medium tier; **67.0% (1340/2000)** on the Typed Decisions split, p50 132 ms/decision, ladder
  c1 9.29 / c2 10.11 / c5 20.34 / c10 21.19 req/s (= decisions/s), boot-verified 2026-10-11 (`.34`),
  18.4 GB, co-location cap 0.20. Retired because `clef-flash` (same 9B tier) measures **70.3%** at
  24.5–33.1 decisions/s. Receipts `~/benchmarks/jev-decision-20261012/` and
  `~/benchmarks/tp12-20261030/jev-9b-decision-vllm/REPORT.md`.
- `recipes/decision/zz-jev-9b-decision-coloc-vllm.yaml` →
  `attic/decision/zz-jev-9b-decision-coloc-vllm.yaml` — non-shippable co-location probe, byte-identical
  to `jev-9b-decision-vllm.yaml` except the consumed `gpu_memory_utilization: 0.20` cap (0.16 was
  refused by vLLM; 0.20 is the working floor). Retired with its JEV-9B family duplicate. Receipt
  `~/benchmarks/embed-colocation-20261018/REPORT.md`.
- `recipes/decision/kai-0.6b-decision-vllm-srun.yaml` →
  `attic/decision/kai-0.6b-decision-vllm-srun.yaml` — 0.6B small CPU arm; **47.5% (949/2000)**,
  p50 5.70 s/request, ladder 0.187 → 0.128 req/s, boot-verified 2026-10-13. Retired behind the
  small-tier winner Sol-2B GGUF (55.0% measured, 5.2 req/s). Receipts
  `~/benchmarks/kai-sol-20261012/` and `~/benchmarks/decision-ensemble-20261015/`.
- `recipes/decision/kev-0.8b-decision-serve.yaml` →
  `attic/decision/kev-0.8b-decision-serve.yaml` — 0.8B CPU pip serve; **46.0% (919/2000)**,
  p50 5,403 ms/request, ladder c1 0.234 / c2 0.235 req/s, measured 2026-10-18; **launch gate cannot
  pass** because `kev.serve` serves no `/health`. Receipt `~/benchmarks/decision-arms2-20261018/`.
- `recipes/decision/laya-decision-serve.yaml` → `attic/decision/laya-decision-serve.yaml` —
  421M CPU pip serve; **36.1% (723/2000)**, near chance (0.362 against a 0.461 majority), p50
  4,290 ms/request, ladder c1 0.449 req/s, measured 2026-10-18. Receipt
  `~/benchmarks/decision-arms2-20261018/`.
- `recipes/decision/d3-edge-decision-vllm-srun.yaml` →
  `attic/decision/d3-edge-decision-vllm-srun.yaml` — 594M CPU vllm-srun edge arm;
  **unmeasured, never booted**: the decision3 loader resolves through the Hub tree API under
  `HF_HUB_OFFLINE=1`, and with the Hub reachable the x86-recorded `cpu` golden block diverges on
  aarch64 by 2–4e-3 against `CPU_TOLERANCE = 1e-3`. Receipts
  `~/benchmarks/decision-arms2-20261018/` and `~/benchmarks/decision-d3-repin-20261022/`.
- `recipes/decision/nox-4b-decision-vllm-srun.yaml` →
  `attic/decision/nox-4b-decision-vllm-srun.yaml` — 4.2B CPU vllm-srun arm; **67.8% (1356/2000)**,
  but the full pass took 14,066 s (3.91 h) at 0.044 req/s, p50 22.8 s/case; boot-verified
  2026-10-21. Retired because clef-flash matches it within 2.5 points at ~29–33 decisions/s.
  Receipt `~/benchmarks/nox4b-20261021/`.
- `recipes/decision/sol-2b-decision-vllm-srun.yaml` →
  `attic/decision/sol-2b-decision-vllm-srun.yaml` — 1.88B CPU vllm-srun sibling of the kept
  Sol-2B Q8_0 GGUF arm; **55.0% (1100/2000)**, p50 15.0 s/case, 5,670 s full pass; boot-verified
  2026-10-13. Retired as the same-model duplicate of the kept GGUF route, which scores the same
  **55.0% (1101/2000)** at ~195 ms/case (5.2 req/s). Receipt `~/benchmarks/kai-sol-20261012/`.

## Retirement batch `retire-abac56e6a401` (2026-12-21)

Operator-selected retirement batch `retire-abac56e6a401`; each line is the authoritative ranked row (score · evidence · verdict · model GB · family) and the batch provenance.

- `recipes/decision/jev-27b-decision-vllm.yaml` → `attic/decision/jev-27b-decision-vllm.yaml` — 37.2 · 2026-11-08T19:39:49Z · verdict unknown · 0.0 GB · JEV-27B. Retired 2026-12-21 in batch `retire-abac56e6a401`.
