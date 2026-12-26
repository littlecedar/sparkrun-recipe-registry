# Receipt: ornith-dflash-ab-20261014

- **Source:** `.30` — `/home/red/benchmarks/ornith-dflash-ab-20261014/`
- **Date:** 2026-10-14
- **Size:** 19 files, 398,044 B (434.2 KB on disk)
- **Cited by:** `attic/ornith/AGENTS.md`; `attic/ornith/NOTES.md`; `attic/DONE.md`

Same-node A/B on the shipped 35B arm (`.31`, `ornith-ai/Ornith-1.5-35B-A3B-NVFP4`):
vendor/first-party DFlash head vs the shipped `jzinno/…-DFlash2` draft.

- C1 @ d0: A0 jzinno n4 **95.89 ± 10.91**; A1 first-party n4 **101.27 ± 5.18**;
  A2 first-party n8 **92.68 ± 7.92**; P2 pinned+seeded n4 **100.16 ± 9.06** t/s.
- d8192 rows: 90.64 / 90.23 / 84.62 / 94.82 t/s; third rows 101.26 / 97.77 /
  92.84 / 95.75 t/s.
- `armP1-pinned-cold.txt`: pinning the draft by SHA alone **fails startup** —
  the SHA-keyed fetch writes no `refs/main`, which the offline draft-config
  lookup needs; seeding `refs/main` fixes it (arm P2 runs).
- Quality battery: **37/37** (easy 19/19, hard 18/18).

**Verdict:** null A/B — the first-party head is indistinguishable at n=4 and
no better at n=8; the jzinno draft stands (now pinned + seeded).
