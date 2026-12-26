# Receipt: benchmark_deepseek-v4.1-flash-exl3-tp6-1m-vllm_spark-arena-v2_tp6.json

- **Source:** `.30` — `/home/red/benchmarks/benchmark_deepseek-v4.1-flash-exl3-tp6-1m-vllm_spark-arena-v2_tp6.json`
- **Date:** 2026-09-25
- **Size:** 200,174 B (200.7 KB on disk)
- **Cited by:** `attic/ds4/PERF-ISSUES.md`

Machine-readable `spark-arena-v2` result for
`deepseek-v4.1-flash-exl3-tp6-1m-vllm` (`bot-lab-21/DeepSeek-V4.1-Flash-EXL3-3.5bpw-Pollard`,
vLLM, TP=6). The YAML sibling records the full run metadata and embedded
recipe (`max_model_len: 1000000`, `max_num_seqs: 8`, `max_num_batched_tokens: 4096`).

- 52 benchmark records (context-load + serving phase per cell), `max_concurrency: 10`,
  3 runs each; `pp=2048`, `tg=128`, prefix caching enabled.
- Depth-0 serving decode: 28.7 / 42.9 / 55.2 / 59.1 t/s at c1/c2/c5/c10.
- Serving decode degrades with context/concurrency: 19.8 (d16384 c2), 13.0
  (d16384 c10), 12.1 (d32768 c2), 7.6 t/s (d32768 c10); d65535 and d100000
  serving cells return 29–54 t/s.
- Context-load phase (`is_context_prefill_phase: true`) collapses to 5.8 / 4.2 /
  3.9 t/s at d65535 c2/c5/c10 and 4.6 / 2.7 / 2.4 t/s at d100000 c2/c5/c10.
- Each record carries full `values` arrays for throughput, TTFR, peak and
  time-series fields.

**Verdict:** the JSON receipt cited by `attic/ds4/PERF-ISSUES.md` §1 and §7 for
the long-context schedule/prefill triage.

Note: the summary table printed in `attic/ds4/PERF-ISSUES.md` §1 does not match
the values in this artifact's 52 records (for example d100000 c10 serving is
51.53 t/s here, not 0.8; d32768 c10 is 7.60 t/s); the artifact's own values are
recorded above.
