# Receipt: glm53-exl3-tp3-trial-20261013

- **Sources:** `.30` and `.31` —
  `/home/red/benchmarks/glm53-exl3-tp3-trial-20261013/`; both are identical
  7-file, 29,319 B copies (53.2 KB on disk each).
- **Date:** 2026-10-13
- **Size:** 7 files, 29,319 B per host
- **Cited by:** `attic/glm/AGENTS.md`; `attic/DONE.md`

GLM-5.3-Flash EXL3 4bpw on TensorFold TP=3 (`./start-tp3.sh`, ranks `.31`–`.33`,
port 8888).

- KV pool **4,841,472 tokens** (`--parallel 8`, each request up to 1,048,576);
  DFlash2 drafts, 64-row verify windows.
- C1: **65.39 ± 6.65 t/s @ d0**, 62.62 ± 3.72 mid, **65.12 ± 8.88 @ d8192**.
- DFlash2 acceptance: 1,443 / 2,026 = **71.2 %** over the run.
- Chat round-trip `27*43` → `1161` (`chat-roundtrip.json`); metrics snapshots
  before/after C1 included.

**Verdict:** TP=3 boot-verified; recorded in `recipes/glm/README.md`.
