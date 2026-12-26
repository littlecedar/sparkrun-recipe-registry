# Receipt: explore-laguna-20261014

- **Source:** `.30` — `/home/red/benchmarks/explore-laguna-20261014/`
- **Date:** 2026-10-14
- **Size:** 31 files, 265,946 B (319.5 KB on disk)
- **Cited by:** `attic/explore/AGENTS.md`; `attic/DONE.md`

Boot and measurement of the Poolside Laguna XS-2.1 arm on `.34`:
`poolside/Laguna-XS-2.1-NVFP4` (revision `d32afde8…`) + first-party
`Laguna-XS-2.1-DFlash` draft (`5c36361a…`), 33B-A3B, vLLM.

- Weights load as NVFP4 (15.4 GiB); draft distributes and spec decode is active.
- Shipped recipe C1: **57.42 ± 3.35 t/s @ d0** and 53.94 / 55.05 @ d8192
  (n=3); ladder and thinking-off sweeps also recorded (`n3/n4/n7` cells,
  46–53 t/s @ d0).
- Battery (`max_tokens: 4096`): **36/37** — easy 19/19, hard 17/18 (miss
  `hard-rev`).
- Round-trip `17*23` → `391`, default and no-think; tool call check passes
  (`toolcheck-shipped.json`).

**Verdict:** shipped and measured; faster and smaller than the lane's kept
arms, sitting just below Kolibri on accuracy.
