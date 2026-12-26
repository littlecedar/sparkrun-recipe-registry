# Receipt: benchmark_deepseek-v4.1-flash-exl3-tp6-1m-vllm_spark-arena-v2_tp6.yaml

- **Source:** `.30` — `/home/red/benchmarks/benchmark_deepseek-v4.1-flash-exl3-tp6-1m-vllm_spark-arena-v2_tp6.yaml`
- **Date:** 2026-09-25
- **Size:** 362,789 B (364.5 KB on disk)
- **Cited by:** `attic/DONE.md`

Full `sparkrun_benchmark` YAML record for the 2026-09-25 `spark-arena-v2` run of
`deepseek-v4.1-flash-exl3-tp6-1m-vllm`.

- Recipe: `bot-lab-21/DeepSeek-V4.1-Flash-EXL3-3.5bpw-Pollard`, runtime vLLM,
  `min_nodes: 6`, container `sha256:204c304d0ae6…` (pinned).
- Benchmark args: `pp=2048`, `tg=128`, prefix caching, `runs=3`, depth grid
  0–100000, concurrency 1/2/5/10, profile `spark-arena-v2`.
- Same 52 benchmark records and CSV payload as the JSON/CSV siblings, plus the
  run's cluster id, six node ids, timestamps (`measured_at` 09:07:56Z,
  `completed_at` 11:44:48Z), embedded recipe text, and the full CSV copy.
- The embedded recipe shows `max_model_len: 1000000`, `gpu_memory_utilization:
  0.8`, `max_num_seqs: 8`, `max_num_batched_tokens: 4096`, `block_size: 128`.

**Verdict:** the complete self-contained benchmark record cited by
`attic/DONE.md` when adding `benchmarking/concurrency-ladder.yaml`.
