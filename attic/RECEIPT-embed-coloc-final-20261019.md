# Receipt: embed-coloc-final-20261019

- **Source:** `.30` — `/home/red/benchmarks/embed-coloc-final-20261019/`
- **Date:** 2026-10-19
- **Size:** 15 files, 108,514 B (151.6 KB on disk)
- **Cited by:** `attic/DONE.md`

Failed three-way attempt on `.34` with embed + rerank up and JEV-9B at its
default 0.20.

- Embed rc=0, rerank rc=0; driver runs JEV under `timeout 400` and records
  `jev rc=124` (timed out).
- `jev.log`: `ValueError: No available memory for the cache blocks. Try
  increasing gpu_memory_utilization` — engine init fails beside the pair.
- Probes after the timed-out launch failed (`probes done rc=7`; JEV probe empty).
  Embed probe returned a 2048-dim vector; rerank `/v1/models` listed
  `Qwen/Qwen3-VL-Reranker-2B`.
- Memory (`free -g`, GiB): idle 4 used / 117 available; all-three state
  78 used / 43 available; after stop 4 used / 117 available.

**Verdict:** failed arm — JEV-9B at 0.20 cannot allocate a KV cache beside the
pair (~43 GiB available); kept as the failure record.
