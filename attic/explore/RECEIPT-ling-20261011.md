# Receipt: ling-20261011

- **Source:** `.30` — `/home/red/benchmarks/ling-20261011/`
- **Date:** 2026-10-11
- **Size:** 3 files, 29,320 B (36.9 KB on disk)
- **Cited by:** `attic/explore/AGENTS.md`

Decode-triage measurement of `inclusionAI/Ling-3.0-flash-int4` (1 node).

- C1 decode: **45.51 ± 5.53 t/s @ d0**; d8192 cells 35.60 ± 2.31 and
  32.28 ± 8.24 t/s.
- `decode-triage.json/.csv/.yaml` carry the full per-run values and the recipe
  surface; the shipped receipt records `extra_body: return_token_ids=false`.
- No battery/needle files in this receipt; the lane doc records Ling at
  37/37 @ 45.5 t/s, 154 GB.

**Verdict:** shipped Ling-3.0-flash baseline measurement (inter-boot variance
recorded beside it in the lane doc).
