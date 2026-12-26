# Receipt: embed-coloc-035fail-20261019

- **Source:** `.30` — `/home/red/benchmarks/embed-coloc-035fail-20261019/`
- **Date:** 2026-10-19
- **Size:** 6 files, 77,331 B (98.3 KB on disk)
- **Cited by:** `attic/DONE.md`

Failed three-way colocation attempt on `.34`: embed (`qwen3-vl-embedding-2b-vllm-b12x`,
0.25, port 8010) + rerank (`qwen3-vl-reranker-2b-vllm-b12x`, 0.30, 8011) +
JEV-9B (`jev-9b-decision-vllm`, 0.35, 8000).

- `driver.log`: embed run rc=0, rerank run rc=0.
- `jev.log`: engine init fails at 0.35 — `Free memory on device cuda:0
  (41.03/121.69 GiB) on startup is less than desired GPU memory utilization
  (0.35, 42.59 GiB)`; readiness probe fails.
- No probe JSONs or memory file were produced; the driver log ends before the
  JEV rc line.

**Verdict:** failed arm — 0.35 leaves JEV-9B no room beside the embed/rerank
pair; kept as the failure record for the DONE closure.
