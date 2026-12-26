# Receipt: ornith-9b-20261014

- **Source:** `.30` — `/home/red/benchmarks/ornith-9b-20261014/`
- **Date:** 2026-10-14
- **Size:** 20 files, 267,195 B (319.5 KB on disk)
- **Cited by:** `attic/ornith/AGENTS.md`; `attic/ornith/NOTES.md`; `attic/DONE.md`

Boot and measurement of `ornith-ai/Ornith-1.5-9B-NVFP4` (snapshot `155f200d…`)
+ first-party `Ornith-1.5-9B-DFlash` on `.30`, 1 node, TP=1, SGLang DFLASH.

- C1 cold: 51.68 ± 13.16 / 49.84 ± 6.37 / 56.57 ± 9.02 t/s; warm:
  **59.42 ± 6.83 t/s @ d0**, 46.72 ± 6.53 mid, 54.06 ± 16.37 @ d8192
  (~51–59 t/s across boots, registry row ≈55).
- Quality battery (`max_tokens: 4096`): **37/37** (easy 19/19, hard 18/18).
- Spec decode engaged: serve log shows `accept len: 2.58`, draft loaded
  (`DFlashDraftModel`, block-size adjustment logged); `/v1/models` serves the
  repo id; TTR port-open 200.5 s, HTTP-ready 218.3 s.

**Verdict:** small single-Spark arm booted and measured; shipped.
