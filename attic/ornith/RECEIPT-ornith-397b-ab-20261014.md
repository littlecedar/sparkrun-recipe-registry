# Receipt: ornith-397b-ab-20261014

- **Source:** `.30` — `/home/red/benchmarks/ornith-397b-ab-20261014/`
- **Date:** 2026-10-14
- **Size:** 28 files, 254,354 B (340.0 KB on disk)
- **Cited by:** `attic/ornith/AGENTS.md`; `attic/ornith/NOTES.md`; `attic/DONE.md`

Same-window A/B on the 4-node 397B flagship arm (`littlecedar/Ornith-1.5-397B-NVFP4-MTP-Graft`,
TP=4 on `.30`–`.33`): grafted MTP head (method `mtp`, 3 tokens) vs the
checkpoint's DFlash head.

- C1 Arm A (MTP): **42.55 ± 2.78 t/s @ d0**, 40.11 ± 2.25 mid, **38.48 ± 1.91 @ d8192**.
- C1 Arm B (DFlash): **37.58 ± 4.45 t/s @ d0**, 37.10 ± 3.02 mid, **33.64 ± 1.13 @ d8192**;
  Arm B is 11.7 % / 12.6 % slower.
- Live spec-decode acceptance: Arm A MTP samples 2.68–3.06; Arm B DFlash
  serve-log samples 3.02 and 3.53 (mean 3.27). Arm A's serve log was not
  preserved — `armA-serve.log.README` records the live sample and the failed
  capture.
- Full `decode-triage` JSON/CSV/YAML sidecars and consolidated state for both
  arms are present; card figure for the shipped arm was 41.86 t/s.

**Verdict:** MTP ships; the DFlash head loses by ~12 % on the same target.
