# Receipt: laguna-s-20261014

- **Source:** `.30` — `/home/red/benchmarks/laguna-s-20261014/`
- **Date:** 2026-10-14
- **Size:** 8 files, 236,036 B (258.0 KB on disk)
- **Cited by:** `attic/explore/AGENTS.md`

Boot and measurement of `poolside/Laguna-S-2.1-NVFP4` + DFlash on `.35`
(1 node, TP=1), at 120k context.

- C1: **20.49 ± 0.93 t/s @ d0**, 21.09 ± 1.54 mid, **20.11 ± 1.71 @ d8192**.
- Battery (`max_tokens: 4096`): **32/37** — easy 18/19, hard 14/18.
- `launch.log` (262,144 window): KV demand 24.0 GiB fp8, KV space 48.7 GiB
  (~531,750 tokens, 2.0× window); `launch-120k.log`: `max_model_len: 122880`,
  KV demand 11.2 GiB, 4.3× window — the 262k headline needs ~0.89 utilization,
  above the repo's 0.85 ceiling.
- Serve log records DFlash acceptance ~2.5 tokens/step; node left with 0
  containers.

**Verdict:** boots and serves 120k at ~20.5 t/s; capped-context single-tenant
entry, below the kept arms on accuracy.
