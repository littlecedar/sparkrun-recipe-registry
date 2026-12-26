# Receipt: kolibri-20261012

- **Source:** `.30` — `/home/red/benchmarks/kolibri-20261012/`
- **Date:** 2026-10-12/13
- **Size:** 7 files, 43,237 B (61.4 KB on disk)
- **Cited by:** `attic/explore/AGENTS.md`; `attic/DONE.md`

Boot and measurement of `Aleph-Alpha/Kolibri-1` (78B FP8) on stock
`vllm/vllm-openai:v0.29.0` with the vendor pure-Python plugin.

- KV cache: 20.03 GiB → **1,961,775 tokens**, 7.48× concurrency at 262,144.
- C1: **47.27 ± 0.10 t/s @ d0**, 46.60 ± 0.04 mid, **46.31 ± 0.12 @ d8192**.
- Battery at default 384: 33/37 (easy 17/19, hard 16/18); at
  `--max-tokens 4096`: **36/37**, reproduced twice with identical results
  (`battery-4096.json`, `battery-4096-run2.json`); the lone miss is
  `needle-1` thinking-budget truncation (37/37 union).
- Plugin verify log: `aleph-alpha-inference 1.0.0`, vLLM 0.29.0.

**Verdict:** built, boot-verified and kept as the explore lane's
accuracy-champion at 1 node.
