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
