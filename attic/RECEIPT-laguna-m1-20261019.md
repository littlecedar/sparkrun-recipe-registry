# Receipt: laguna-m1-20261019

- **Source:** `.30` — `/home/red/benchmarks/laguna-m1-20261019/`
- **Date:** 2026-10-19
- **Size:** 1 file, 2,868 B (8.2 KB on disk)
- **Cited by:** `attic/DONE.md`

`REPORT.md` for the first Laguna-M.1 TP=2 boot attempt on `.34`/`.35`, which
failed during model distribution.

- Distribution reached 92.14 / 129.75 GiB (≈175–185 MiB/s, ~8.5 min) then died:
  `File reconstruction error: IO Error: No space left on device (os error 28)`.
- Head root was 100 % full — 1.7 GB free of 3.7 TB with a 3.2 TB HF cache; nodes
  had 730 GB (.34) and 320 GB (.35) free and were left clean.
- Partial repo removed with `hf cache rm` (freed 97.2 GB; head at 93 GB free).
- Recipe command fixed before the attempt to use `{model}` + `--revision
  {model_revision}` instead of a hard-coded snapshot path; the identity negative
  control test was updated.

**Verdict:** not booted; blocked on head free space (register #45). The second
attempt booted on 2026-10-20 (`laguna-m1-20261020/`).
