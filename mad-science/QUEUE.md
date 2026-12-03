# The task queue (`mad-science/queue.json`)

**The normative contract is machine-readable.** `mad-science/queue.schema.json` — emitted by
`tools/task-queue.py schema` and checked by `schema --check` — declares the nine states, the fields
each state requires/permits/forbids, the legal transitions and the terminal state. The design
rationale is `mad-science/REGISTER-DESIGN.md`. This file intentionally does **not** restate those
rules; a doc that contradicts the schema is a doc bug.

## Owner policy (2026-10-26, verbatim)

> The amount of time something takes should only determine its position in the queue — heavier
> tasks (more time) sink lower in the queue. Lighter tasks (less time) float to the top. A task's
> weight is reduced by a value equal to the weight of tasks it blocks. This means that if a queue
> is 48 hours deep, a task that takes 24 hours at the bottom of the queue would be pushed to the
> top of the queue if it is blocking 24 hours worth of other tasks.

and the standing override: DeepSeek-V4.1-Flash-1017 is the primary model, GLM-5.3 and
GLM-5.3-Flash secondary; unblocking and running work for them goes first.

`weight = estimate_h - sum(estimate_h of everything the row transitively blocks)`, ascending, with
the priority-model tier applied first; `tools/task-queue.py queue` computes it (`--json` is the
scheduler's plan source).

## Operating the register

Read (no writes): `queue`, `queue --json`, `render --board`, `render --board --stale`, `graph`,
`questions`, `check` (first defect), `audit` (every defect, exit 1).

Write (one read → mutate → one validated `_save`): `add`, `update` (one row, or a batch with
`--unset`/`--state`/`--claimed-by`), `done`, `block`, `unblock`, `summarize`, `schema --write`.

Repair: `repair` prints the per-row plan and writes nothing; `repair --apply` transposes every
wrong row in memory, validates the whole register once and writes once. It never rewrites a `done`
row's state/evidence/job id and fails closed (an unprovable row becomes `blocked` behind a
`repair-<id>` ask row naming what is missing). A staged recipe is not a promotion — the authoring
gate commits and pushes the recipe with the register before a row is `queued`.

One writer: `tools/task-queue.py`. The board (`mad-science/STATUS.md`) is a derived view rendered
by `tools/board-render.py`; `tools/board-tick.py` runs `audit` before publishing and publishes an
error block instead of a derived board when the register is invalid.

## Session protocol

A session claims preparation work with `update --state researching|authoring --claimed-by
<session>` and states what it is doing in `notes`; `done --evidence <receipt>` closes a running
row, `retired: <why>` retires a pre-running one. The queue is the register; `mad-science/TODO.md`
is the frozen archive — the one markdown input any tool parses (`orphans` reads its open-item
checkboxes and the `archive-frozen` marker).
