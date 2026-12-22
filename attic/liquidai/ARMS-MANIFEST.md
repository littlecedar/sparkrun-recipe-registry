# `attic/liquidai/` — archived Liquid AI recipes

**What this is.** Declined tombstones from the `liquidai` lane, kept **tracked** as provenance. The
lane guide is in [`../../recipes/liquidai/README.md`](../../recipes/liquidai/README.md); this
manifest records the dispositions.

## Declined updates (2026-12-22)

- `attic/liquidai/zz-declined-superiilab-sii-lfm3-1.7b-vortecks-abliterated-q4_0.yaml` — archival
  tombstone for update finding `a2e5a4dc8209` (`D:newer-quantisation`,
  `superiilab/Sii-LFM3-1.7B-Vortecks-Abliterated-Q4_0` @ `56cc76c01020c20acd35d05b9a41f29c2099c6d2`),
  declined 2026-12-22; the repo publishes no GGUF (only a macOS-only `.siic` capsule) and is an
  abliterated Q4_0 derivative, so `recipes/liquidai/liquidai-lfm3-1.7b-q4km-llamacpp.yaml` stays on
  the vendor pin. Not a runnable arm.
# `attic/liquidai/` — archived liquidai-lane arms (provenance)

Nothing here is served by the registry; `recipes/liquidai/` keeps the lane's shipped LFM3 arms and
indexes them from its own `README.md`. This directory holds declined-update tombstones and retired
probe arms that already have a recorded verdict, kept tracked so the finding identity and any
measurement are never lost and the restore is one `git mv` away.

**Policy.** An arm lands here when its question is answered — measured cell, quoted refusal or a
declined update finding — and the lane README row keeps the measured numbers (or this manifest
carries them). Recipes here are **frozen provenance**: do not retune them and do not clear a
`sparkrun recipe validate` warning by editing them, because `attic/` is outside the registry gate.
To restore, `git mv` the file back to `recipes/liquidai/` and delete its row here.

## Manifest

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `zz-declined-superiilab-sii-lfm3-1.7b-peymandc-heretic-q4km.yaml` | llama-cpp (archive placeholder, `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261210`) | Declined tombstone for update finding `4ec0b557fdb3` (`D:newer-quantisation`): `superiilab/Sii-LFM3-1.7B-Peymandc-Heretic-Q4_K_M` is a Super ii signed `.siic` capsule (no `.gguf`, requires Sii Unfold on macOS Apple Silicon) and a third-party abliterated derivative, not a newer quantisation of `LiquidAI/LFM3-1.7B-GGUF:Q4_K_M`. Never booted | — (not runnable; decline triage only) | — |
