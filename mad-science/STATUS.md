**RETIRED 2026-12-06 — frozen provenance; autofactory is the live work record (`http://127.0.0.1:8420/board/`).**

# Board
_Generated 2026-12-03 16:40 ET_

## Register audit FAILED — no derived board was published

`tools/task-queue.py audit` refused `mad-science/queue.json`; every cell this tick could
derive would describe a register no tool may act on. The violations, one per line:

```
thread: ask-permit-park-embed-mistral-multimodal-embed-1b is an open ask that names no board thread
thread: ask-permit-park-mt-hy-mt3-30b-a3b is an open ask that names no board thread
thread: ask-permit-park-pin-cve-d-rebuilds is an open ask that names no board thread
thread: ask-permit-park-ask-pin-cve-b-sglang-authoring is an open ask that names no board thread
thread: ask-permit-park-ask-pin-cve-c-vllm-authoring is an open ask that names no board thread
thread: ask-permit-park-ask-campaign-mt-hy-mt3-30b-a3b is an open ask that names no board thread
task-queue: 6 open ask(s) name no board thread: ask-permit-park-embed-mistral-multimodal-embed-1b, ask-permit-park-mt-hy-mt3-30b-a3b, ask-permit-park-pin-cve-d-rebuilds, ask-permit-park-ask-pin-cve-b-sglang-authoring, ask-permit-park-ask-pin-cve-c-vllm-authoring, ask-permit-park-ask-campaign-mt-hy-mt3-30b-a3b
```

Repair is the only sanctioned fix — plan first, then write once:

```
uv run python -B tools/task-queue.py repair          # per-row table, writes nothing
uv run python -B tools/task-queue.py repair --apply  # one validated write
```

`tools/task-queue.py audit` found 7 violation(s) at this tick.
