# explore receipt digest

Frozen receipt evidence. `gc-sweep` appends one line per retired receipt before
the receipt row and its artifact tree are deleted; never rewrite a line here,
because the delete phase verifies each line's bytes against `origin/<base>`
before it removes anything.

## Arm

- `rcpt-6d43b8797b82` item `item-016b4c31e323` run `run-b48d076545ce` 2026-12-08 [arm] `recipes/explore/inkling-2-mini-nvfp4-flare.yaml`: boot preflight_failed, unmeasured
- `rcpt-f4f44634fe6a` item `item-bb448b2fe358` run `run-f3e80b192080` 2026-12-09 [arm] `recipes/explore/hy-mt3-30b-a3b-q4km-translation-llamacpp.yaml`: boot boot_failed, unmeasured
- `rcpt-a3e0186cf1a2` item `item-bb448b2fe358` run `run-1222148cb388` 2026-12-09 [arm] `recipes/explore/hy-mt3-30b-a3b-q4km-translation-llamacpp.yaml`: boot launcher_exited, unmeasured, ttr 1.5s
