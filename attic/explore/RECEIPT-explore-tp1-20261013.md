# Receipt: explore-tp1-20261013

- **Source:** `.30` — `/home/red/benchmarks/explore-tp1-20261013/`
- **Date:** 2026-10-13
- **Size:** 11 files, 105,664 B (131.1 KB on disk)
- **Cited by:** `attic/explore/AGENTS.md`; `attic/explore/ARMS-MANIFEST.md`

TP=1 re-measurement on `.35` of the two fastest explore arms, plus a mod
second-launch defect (`RESULTS.txt`).

- Nemotron-3.5-Lightning 30B NVFP4 DSpark: d0 c1 **70.10 ± 14.11 t/s** vs
  shipped 77.65 ± 9.82 (−9.7 %, inside the 7–25 % inter-boot noise floor);
  d8k **77.19 ± 27.93** vs 76.30 (+1.2 %). SpecDecoding acceptance-length
  samples were 1.53–1.72 (mean ~1.66) vs the shipped 3.67 / 88.9 % claim —
  draft engaged but the shipped acceptance did not reproduce. Battery 33/37
  with the identical miss set (`wp-3`, `hard-arith-1`, `hard-arith-2`,
  `trick-3`).
- Kolibri-1 78B FP8: d0 **46.46 ± 0.18 t/s** vs 47.27 (−1.7 %), d8k
  **45.41 ± 0.10** vs 46.31 (−1.9 %) — uniform ~1.8 % offset; shipped results
  stand.
- Defect: `install-kolibri-plugin` marks the install in persistent
  `/cache/runtime/` while the package lives in the ephemeral container layer, so
  every launch after the first dies at `pre_exec` with
  `ModuleNotFoundError: aleph_alpha_inference`; workaround was removing the
  stale marker.

**Verdict:** headline C1s hold; no doc edit; kolibri mod marker bug recorded.
