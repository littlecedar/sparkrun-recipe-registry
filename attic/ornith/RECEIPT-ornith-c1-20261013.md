# Receipt: ornith-c1-20261013

- **Source:** `.30` — `/home/red/benchmarks/ornith-c1-20261013/`
- **Date:** 2026-10-13
- **Size:** 4 files, 79,492 B (90.1 KB on disk)
- **Cited by:** `attic/ornith/AGENTS.md`; `attic/DONE.md`

Pinned-harness C1 re-measurement of `ornith-ai/Ornith-1.5-35B-A3B-NVFP4` on
`.35` (snapshot `94e431d9…`), `benchmarking/decode-triage.yaml`, decode phase.

- C1: **99.62 ± 9.05 t/s @ d0**, 93.31 ± 4.69 mid, **100.19 ± 3.93 @ d8192**
  — the prior ~100 t/s headline holds.
- Spec decode engaged: serve-log `accept len` samples 2.48–2.65 (~2.54 mean).
- Warm boot TTR port-open **95.096 s**, HTTP-ready 97.835 s.

**Verdict:** C1 re-measurement confirms the shipped headline.
