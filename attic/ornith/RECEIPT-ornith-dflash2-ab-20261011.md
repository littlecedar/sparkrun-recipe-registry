# Receipt: ornith-dflash2-ab-20261011

- **Source:** `.30` — `/home/red/benchmarks/ornith-dflash2-ab-20261011/`
- **Date:** 2026-10-11
- **Size:** 27 files, 256,866 B (303.1 KB on disk)
- **Cited by:** `attic/ornith/AGENTS.md`; `attic/DONE.md`

Same-node ladder A/B of the DFlash2 author's 114.2 t/s reference config against
the shipped 35B Ornith arm (decode phase, n=5).

- Ladder @ d0 (t/s): control 106.81 ± 10.47; honed control 99.33 ± 8.84;
  draft10 86.49; marlin 108.91 and repeat 103.36; extra_buffer 103.22;
  ssm-float32 90.37; full-author 84.63.
- Same-config spread on the node is ~7.5 %; marlin's two runs straddle it,
  while draft10/full-author/float32 sit outside the noise.
- `control2b-honed` is voided: the `.35` boot lost spec decode (30.77 t/s, partial
  cells) and was OOM-killed — a memory-starved node, not a recipe change.

**Verdict:** closed as a negative result with receipts — no knob is
distinguishable from boot noise; the shipped config stands.
