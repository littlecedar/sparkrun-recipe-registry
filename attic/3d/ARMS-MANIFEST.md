# `attic/3d/` — archived 3d-lane recipes

Nothing here is served by the registry; `recipes/3d/` keeps the lane guide and the candidate survey.
This directory holds retired arms that already have a recorded verdict, kept tracked so the measurement
is never lost and the restore is one `git mv` away.

**Policy.** An arm lands here when its question is answered — a measured cell or a quoted refusal. Recipes
here are **frozen provenance**: do not retune them and do not clear a `sparkrun recipe validate` warning by
editing them, because `attic/` is outside the registry gate. To restore, `git mv` the file back to
`recipes/3d/` and delete its row here.

## Manifest

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `zz-qwen35-4b-3d-coder-q4km-llamacpp.yaml` | llama.cpp (`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261210@sha256:c6eddf71…`) | The lane's first arm: `ccore/Qwen3.5-4B-3D-Coder` Q4_K_M in-repo GGUF plus the BF16 projector on llama-server, single-file Three.js scenes | **Measured-rejected, 2026-11-07:** the 213-prompt render-gate battery scored **97/213 (45.5%)**, below the pre-registered gate; `retire-select` score 49.5, verdict `failed` | `~/benchmarks/tp12-20261107/zz-qwen35-4b-3d-coder-q4km-llamacpp-r2/` (`REPORT.md` + `gate-30/35/merged.json`) |

*Archived 2026-12-22 after the render-gate battery closed. Model `ccore/Qwen3.5-4B-3D-Coder` retained in the archive for provenance.*
