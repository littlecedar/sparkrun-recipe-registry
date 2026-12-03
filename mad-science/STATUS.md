# Board
_Generated 2026-12-03 02:09 ET_

## Register audit FAILED — no derived board was published

`tools/task-queue.py audit` refused `mad-science/queue.json`; every cell this tick could
derive would describe a register no tool may act on. The violations, one per line:

```
embed-mistral-multimodal-embed-1b: authoring names a bootable recipe — move it to queued
embed-skill-venus-0.6b: authoring names a bootable recipe — move it to queued
inkling-2-mini-pi-lora: authoring names a bootable recipe — move it to queued
mt-hy-mt3-30b-a3b: authoring names a bootable recipe — move it to queued
lingsante-humming-graph-capture: authoring names a bootable recipe — move it to queued
audit: 5 defect(s) in 282 row(s)
task-queue: register invalid: run `repair --apply` (dry-run first) to correct 5 defect(s)
```

Repair is the only sanctioned fix — plan first, then write once:

```
uv run python -B tools/task-queue.py repair          # per-row table, writes nothing
uv run python -B tools/task-queue.py repair --apply  # one validated write
```

`tools/task-queue.py audit` found 7 violation(s) at this tick.
