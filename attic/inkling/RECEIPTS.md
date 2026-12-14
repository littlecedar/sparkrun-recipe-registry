# inkling receipt digest

Frozen receipt evidence. `gc-sweep` appends one line per retired receipt before
the receipt row and its artifact tree are deleted; never rewrite a line here,
because the delete phase verifies each line's bytes against `origin/<base>`
before it removes anything.

## Arm

- `rcpt-a2b8867437eb` item `item-6ff1357725aa` run `run-e15a6732719b` 2026-12-13 [arm] `recipes/inkling/zz-inkling-2-mini-rightnow-dflash2-vllm-retest-baseline.yaml`: boot healthy, oom clean, measured, legs 2, rungs 4, max_tokens 4096
- `rcpt-cec26ac2ab16` item `item-b3149d8f1b29` run `run-01136c07e049` 2026-12-13 [arm] `recipes/inkling/zz-inkling-2-mini-nvfp4-dflash2-vllm-retest-baseline.yaml`: boot healthy, oom clean, measured, legs 2, rungs 4, max_tokens 4096
