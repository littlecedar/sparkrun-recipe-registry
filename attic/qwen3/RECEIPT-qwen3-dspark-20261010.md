# Receipt: qwen3-dspark-20261010

- **Source:** `.30` — `/home/red/benchmarks/qwen3-dspark-20261010/`
- **Date:** 2026-10-10
- **Size:** 3 files, 28,415 B (36.9 KB on disk)
- **Cited by:** `attic/qwen3/ARMS-MANIFEST.md`

Decode-triage measurement of `RadixArk/Qwen3.8-27B-NVFP4` with the DSpark
spec-decode path (`qwen3.8-27b-nvfp4-dspark-sglang.yaml`, 1 free node).

- C1 decode: **28.46 ± 3.84 t/s @ d0**, 25.97 ± 2.97 mid, **28.43 ± 1.62 @ d8192**.
- Lane comparison: 28.46 vs 33.76 t/s for the DFlash2 arm — a **−16 %** loss.
- The DSpark path boots on GB10; the card's GB300/H200 numbers do not transfer
  to SM121.

**Verdict:** measured and rejected; the DFlash2 arm remains the lane choice.
