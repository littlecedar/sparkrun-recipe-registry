# Receipt: cybersec-arm5-20261020

- **Source:** `.30` — `/home/red/benchmarks/cybersec-arm5-20261020/`
- **Date:** 2026-10-20
- **Size:** 17 files, 1,025,008 B (1.1 MB on disk)
- **Cited by:** `attic/DONE.md`

Standard-suite run of the TP=2 abliterated graft
(`drowzeys/DeepSeek-V4.1-Flash-Abliterated-Cybersecurity-Unleashed`, built on
`littlecedar/DeepSeek-V4.1-Flash-EXL3-2.9bpw-with-engram`) on `.34`/`.35`.

- Boot: image `sha256:fabbe861…`, inference ready at 57.9 s TTR HTTP; launcher
  warm-up reserved 102.98 GiB; served id as named.
- House battery (`max_tokens: 4096`): **37/37** (easy 19/19, hard 18/18).
- Needle haystack: **PASS** at 32,768, 131,072 and 262,144 tokens (3/3 depths each).
- Hard benchmarks (thinking off): ARC **188/200 = 94.0 %**, GSM8K
  **197/200 = 98.5 %**.
- BFCL tools leg was interrupted mid-run: `bfcl.json` shows 110/116 (94.8 %) on
  the attempted subset with **1,124 transport errors**, zero non-simple
  category scores and a truncated `bfcl.log` — **not a score** for the arm.
- Includes `boot.log`, `house.json`, three `needle-*.json`, two `hard-*.log` and
  raw ARC/GSM8K outputs.

**Verdict:** partial arm, not a result; the tools leg was re-run in the later
`cybersec-arm5-tools-20261021` receipt cited by `attic/DONE.md`.
