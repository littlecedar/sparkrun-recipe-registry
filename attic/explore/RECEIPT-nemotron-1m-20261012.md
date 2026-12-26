# Receipt: nemotron-1m-20261012

- **Source:** `.30` — `/home/red/benchmarks/nemotron-1m-20261012/`
- **Date:** 2026-10-12/13
- **Size:** 9 files, 84,602 B (106.5 KB on disk)
- **Cited by:** `attic/explore/AGENTS.md`; `attic/explore/ARMS-MANIFEST.md`; `attic/DONE.md`

1M-context measurement of `nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-NVFP4`
on `.35` (`max_model_len: 1000000`, `gpu_memory_utilization: 0.91`).

- vLLM accepts the window: KV cache **87.27 GiB → 21,344,213 tokens**
  (21.34× at 1M per request).
- Needle ladder at 1M: **PASS** 10/50/90 at ~981k prompt tokens (~796 s each);
  first run with the Ling ratio is kept as the TRUNCATED receipt (`probe-run1.log`).
- C1 decode: **72.16 ± 15.14 t/s @ d0**, 67.98 ± 5.68 mid, 69.31 ± 10.70 @ d8192.
- Boot log records ~1 GiB free and swap allocated during 1M prefills; no
  swap-in/out under needle load; sustained multi-tenant load untested.

**Verdict:** card's 1M claim confirmed on GB10; the 262k/0.80 recipe stays the
shipped default.
