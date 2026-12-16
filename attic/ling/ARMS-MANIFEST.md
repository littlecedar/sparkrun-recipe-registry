# `attic/ling/` — archived Ling-lane arms (provenance)

Retired diagnostic variants of the `recipes/ling/lingsante-3.1-flash-mxfp4-tp4-sglang-nograph.yaml`
arm. Nothing here is served by the registry; `recipes/ling/README.md` keeps the shipped arm and
the verdicts, and this directory keeps the recipes tracked so the measurements are never lost and
the restore is one `git mv` away.

**Policy.** Recipes here are **frozen provenance**: do not retune them and do not clear a
`sparkrun recipe validate` warning by editing them, because `attic/` is outside the registry gate.
To restore, `git mv` the file back to `recipes/ling/` and delete its row here.

## Manifest

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `lingsante-3.1-flash-mxfp4-tp4-sglang-nospec.yaml` | SGLang (Ling day-0 derivative) | `lingsante-3.1-flash-mxfp4` with `--speculative-algorithm NEXTN` omitted, decode CUDA graphs on | **Measured negative, 2026-12-16:** weights loaded in 645 s (71.74 GB rank 0), then decode graph capture failed `32 != 232` (`num_tokens_per_req=1`, bs `[1, 2, 4, 8, 12, 16, 24, 29]`) — the same 8×4 Humming row buffer as the primary and nograph arms, so speculative decode is not the cause | `.31:~/benchmarks/lingsante-graph-20261202/nospec/` (task `0333ef808ddac471_c53dcafc7f95`) |
| `lingsante-3.1-flash-mxfp4-tp4-w4a16-sglang.yaml` | SGLang (Ling day-0 derivative) | `lingsante-3.1-flash-mxfp4` with `SGLANG_HUMMING_INPUT_QUANT_CONFIG` unset (BF16 expert activations) and mem-fraction 0.78 | **Unmeasured:** authored, never booted; retired in the 2026-12-16 lane consolidation as the remaining untested axis after spec decode was falsified | — |

*Archived 2026-12-16 by the ling lane consolidation.*
