# Receipt: benchmark_deepseek-v4.1-flash-exl3-tp6-1m-vllm_spark-arena-v2_tp6.csv

- **Source:** `.30` — `/home/red/benchmarks/benchmark_deepseek-v4.1-flash-exl3-tp6-1m-vllm_spark-arena-v2_tp6.csv`
- **Date:** 2026-09-25
- **Size:** 24,856 B (28.7 KB on disk)
- **Cited by:** `attic/ds4/PERF-ISSUES.md`

CSV export of the 2026-09-25 `spark-arena-v2` benchmark of
`deepseek-v4.1-flash-exl3-tp6-1m-vllm` (model
`bot-lab-21/DeepSeek-V4.1-Flash-EXL3-3.5bpw-Pollard`, vLLM, TP=6 on six nodes,
container `sha256:204c304d…`).

- 104 rows = 52 benchmark records (context-load and serving phase per cell);
  `pp=2048`, `tg=128`, prefix caching on, 3 runs per cell.
- Grid: depth {0, 4096, 8192, 16384, 32768, 65535, 100000} × concurrency
  {1, 2, 5, 10}; depth 0 has serving rows only.
- Columns carry `t_s_mean/std`, per-request `t_s_req`, peak throughput, TTFR,
  estimated prefill throughput, and end-to-end TTFT.
- Same numbers as the JSON/YAML siblings: healthy short-context decode
  (28.7–59.1 t/s at depth 0), collapse at 16384/32768 with c≥2 (down to
  7.6–13.0 t/s serving), context-load throughput down to 2.4–5.8 t/s at
  65535/100000 with c≥2.

**Verdict:** the raw CSV receipt for the schedule-boundary pathology triaged in
`attic/ds4/PERF-ISSUES.md`.
