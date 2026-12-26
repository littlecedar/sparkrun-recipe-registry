# Receipt: ornith-trials-20261018

- **Source:** `.30` — `/home/red/benchmarks/ornith-trials-20261018/`
- **Date:** 2026-10-18
- **Size:** 5 files, 16,748 B (28.7 KB on disk)
- **Cited by:** `attic/ornith/NOTES.md`

`REPORT.md` plus needle JSONs for the `.35` queue: only item 1 (YaRN ~1M needle
gate) ran and only partly; items 2–4 were never started.

- Boot (TP=1, `.35`, `mem-fraction 0.85`, no draft): `max_model_len: 1000000`,
  `max_total_num_tokens: 1194369`, KV pool 5.70 GB K + 5.70 GB V fp8_e4m3,
  `available_gpu_mem: 12.38 GB`, warm boot ~75 s to `/v1/models`.
- Gate results: 262k / 512k / 768k all **PASS 3/3**; 1M depth 10 **PASS** at
  977,427 prompt tokens (97.74 % of requested, 1737.1 s) — 10/10 measured depths
  retrieved; 1M depths 50 and 90 **not run** (queue cut).
- Prefill scaling single-stream: 150 s @262k, 510 s @512k, 1090 s @768k,
  1737 s @~977k.
- Deviations recorded: `--timeout 3000 --max-tokens 512` instead of 64-token
  budget; 1M rung invoked per depth; `SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1`
  is load-bearing.

**Verdict:** partial gate — strong PASS through 768k plus 1M d10, but no
complete 1M verdict (`big_context` claim/row stay unset).
