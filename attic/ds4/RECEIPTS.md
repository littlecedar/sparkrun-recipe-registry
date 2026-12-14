# ds4 receipt digest

Frozen receipt evidence. `gc-sweep` appends one line per retired receipt before
the receipt row and its artifact tree are deleted; never rewrite a line here,
because the delete phase verifies each line's bytes against `origin/<base>`
before it removes anything.

## Arm

- `rcpt-b407fd2817e0` item `item-bb83e6c1048a` run `run-560e9a3de808` 2026-12-08 [arm] `recipes/ds4/zz-deepseek-v4.1-flash-1017-nvfp4-tp4-1m-vllm.yaml`: boot dead, unmeasured, ttr 118.9s

## Support items

- `rcpt-51942108ebd0` item `item-2dc0492b2830` run `run-b0a085dce294` 2026-12-08 [support] `recipes/ds4/zz-deepseek-v4.1-flash-1017-nvfp4-tp4-1m-vllm.yaml`: boot dead, unmeasured, ttr 116.5s
