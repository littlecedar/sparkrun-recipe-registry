# The task queue protocol (`queue.json` + `tools/task-queue.py`)

Owner policy, 2026-10-26 (verbatim; answered in `GUIDANCE.md` §2/§4, file since trimmed — the
dated decisions live in `TODO.md` §"Retry queue — window 4"):

> The amount of time something takes should only determine its position in the queue — heavier
> tasks (more time) sink lower in the queue. Lighter tasks (less time) float to the top. A task's
> weight is reduced by a value equal to the weight of tasks it blocks. This means that if a queue
> is 48 hours deep, a task that takes 24 hours at the bottom of the queue would be pushed to the
> top of the queue if it is blocking 24 hours worth of other tasks. You could write a python
> script to weigh tasks, calculate what they're blocking, and update the queue accordingly. You
> would need to define a standard task schema and queue protocol.

> DeepSeek-V4.1-Flash-1017 is our primary model at this time, with GLM-5.3 and GLM-5.3-Flash as
> our secondary models of interest. Always prioritize unblocking and running items related to
> those models until told to do otherwise.

This document is that schema and protocol. The data is `mad-science/queue.json` (tracked, JSON,
human-diffable); the tool is `tools/task-queue.py` (stdlib-only; `tools/README.md` §task-queue.py
carries the command reference and exit codes). Since **2026-11-03 the queue is the register** and
`TODO.md` is a frozen archive (§Relationship to TODO.md); the board's work queue is rendered from it.

## Contents

- [Task schema](#task-schema)
- [Weight](#weight)
- [Priority tiers (the owner's standing override)](#priority-tiers-the-owners-standing-override)
- [States and transitions](#states-and-transitions)
- [Session protocol](#session-protocol)
- [Fail-closed contract](#fail-closed-contract)
- [Lint, the job check, and the summary digest](#lint-the-job-check-and-the-summary-digest)
- [Deliberate omission: `decisions` is not a JSON array](#deliberate-omission-decisions-is-not-a-json-array)
- [Relationship to TODO.md](#relationship-to-todomd)

## Task schema

Top level of `queue.json`: `priority_models` (the tier list, below) and `tasks` (the list). Every
task carries every field — a missing field must fail `check`, not default silently. The one
deliberate exception is the machine-runnable triple below (`recipe`/`tp`/`env`), which is absent on
every row a scheduler may not boot:

| Field | Type | Meaning |
|---|---|---|
| `id` | string, unique | Stable identifier; referenced by `blocks`/`blocked_by`. Never reuse an id. |
| `title` | string | One-line human description. |
| `estimate_h` | number > 0, or 0 on `backlogged` | The task's own cost in hours. Uncertain estimates carry `estimate: provisional` in `notes`. A missing or non-numeric estimate is a validation error — the tool never guesses — and `0` is legal only on `backlogged` (`add --state backlogged` defaults it), because every row being prepared, run or retired states its cost. |
| `blocks` | list of ids | Tasks this task blocks (its dependents). Edges point task → dependent. |
| `blocked_by` | list of ids | The stored mirror: every task whose `blocks` names this one. Maintained by the tool on every mutation; `check` fails if it drifts from the derived mirror. Structural only — a task whose blockers are all `done` is runnable even if `blocked_by` is non-empty. |
| `state` | `backlogged` / `researching` / `authoring` / `queued` / `scheduled` / `running` / `blocked` / `ask` / `done` | The state machine below. `backlogged` is the idea bucket (unowned, may be sparse); `researching` and `authoring` are the preparation phase under a claim; `queued` is prepared and unowned; `scheduled` is a dispatcher's assignment and `running` a worker's claim on a literal job; `blocked` is the only state that carries live blockers, and it must name at least one; `ask` is an owner question as its own root row; `done` is terminal. |
| `model` | string, free tag | The model the task serves, e.g. `dsv4.1-1017`, `glm-5.3`, `glm-5.3-flash`, or empty. Drives tiering (below). |
| `node_cost` | `` / `single` / `pair` / `quartet` | Fleet cost of the task's run; with a `recipe` it must equal the row's `tp` (1/2/4 nodes). |
| `notes` | string | Caveats, claim stamps, `estimate: provisional` markers. |
| `provenance` | string | Pointer into the work record (`TODO.md` §section, `DEEPSEEK.md` §…, `GUIDANCE.md` §…). A queued task with no provenance is a defect. |
| `scheduled_by`, `scheduled_at` | strings, optional | Set by `update --state scheduled --scheduled-by <dispatcher> --window <name>` (the tool stamps the UTC timestamp). The pair exists only on a `scheduled` row: any exit clears it, and a `scheduled` row with no dispatcher is refused. Who may schedule is defined in §States and transitions. |
| `claimed_by`, `claimed_at` | strings, optional | Set by `update --state researching\|authoring\|running --claimed-by <session>` (the tool stamps the UTC timestamp). A claim exists only on a claim state: the tool clears the pair on every exit except rework from `running` into `researching`/`authoring`, which keeps its owner, and `check` fails on any other row that still carries either field. The repair is `update --id <row>` on that row, which clears the pair before validating — `check`/`queue` still refuse the file, so a claim left by a peer's older tool version is repaired, not laundered. |
| `recipe` | string, optional | **Machine-runnable rows only**: the arm's recipe, relative to the repo root (`recipes/<lane>/<arm>.yaml`). Must be a *tracked* file in the register's checkout and present in the worktree — a row naming a recipe a clone cannot resolve is a defect, never a row a scheduler skips in silence. |
| `tp` | integer, optional | Machine-runnable rows only, required once `recipe` is given: nodes the arm takes, one of `1`/`2`/`4`, equal to `node_cost`'s count (`single`=1, `pair`=2, `quartet`=4). A mismatch is refused: the row would disagree with itself about how much fleet it holds. |
| `env` | object of strings, optional | Machine-runnable rows only: environment overrides for the launch (`ARM_OPTS`, `ARM_TAG`, …). Absent means none. |
| `artifact` | string, optional | The file the authoring phase produced (a recipe, Dockerfile, script, doc). Required by `authoring → queued`, which must also carry the validate/render receipt in `evidence`. |
| `window` | string, optional | The dispatcher's assignment slot (`session:<dispatcher>`, a fleet window name). Required on `scheduled` beside `scheduled_by`; any exit from `scheduled` clears it. |
| `job_id` | string, optional | The literal job a `running` row holds — the sparkrun task id for a boot, the worker's own handle for code/doc work. Required on `running`; the fleet campaign seeds it with the attempt's run id and upgrades it from the executor's `task-id.txt`. `done` keeps it as history, and a `done` row that carries one must carry `evidence`. |
| `evidence` | string, optional | The receipt that proves the row landed: a measurement dir, commit sha, `file:line`, or an answer on an `ask`. Required for `running → done`; a close from any pre-running state must start with `retired:` (a retirement with its reason). |
| `summary`, `summary_src`, `summary_at` | strings, optional | The board cell written once by `summarize --id X --summary …` (or `add --summary`): `summary` is one sentence ≤240 chars, `summary_src` is sha256 over `notes`+`\x1f`+`evidence` (UTF-8), `summary_at` the UTC stamp. A row with no `summary` renders its state and truncated note as before. Editing `notes` or `evidence` makes `summary_src` stale — `render --board --stale` lists those ids and the board falls back to the note — while a state transition, `title`, `estimate_h`, `model`, `node_cost` and `provenance` do not enter the hash, so moving a row between phases never blanks its cell. `summary` without `summary_src` is refused: a hand-written cell that never invalidates is the defect the pair prevents. |

### Machine-runnable rows

Most rows are authoring, docs or analysis work: no `recipe`/`tp`, `check` stays green, and **no
scheduler may boot them**. A row with both fields is a unit of fleet work — a campaign director uses
the register as its plan source (`campaign/DESIGN.md` §Queue mode) and boots exactly these, in the
ordering below.

The three fields are optional *as a set*: `tp` without `recipe` names no arm, `recipe` without `tp`
asks a scheduler to guess a node count, each a defect. `env` defaults to empty. Every other schema
field stays required.

Add or change them through the tool, never by hand:

```sh
uv run python -B tools/task-queue.py add --id X --title "…" --estimate-h 3 \
    --node-cost pair --recipe recipes/3d/zz-arm.yaml --tp 2 --env ARM_TAG=d4
uv run python -B tools/task-queue.py update --id X --env "ARM_OPTS=--serve-debug acceptance"
```

`update --env` merges pairs into the existing object, so one override changes without restating the
rest. `queue --json` prints the same ordering as the human table, machine-readable — that is the plan
source, so a scheduler never re-derives the weight arithmetic. A campaign that boots a row claims it
through the tool (`update --state running --claimed-by sparkrun-campaign:<campaign> --job-id
<arm>@<attempt>`, the attempt's run id until the launch names its container, then upgraded from the
executor's `task-id.txt`) and closes it with `--state done --evidence <measurement dir>` or, for a
skip whose citation records the negative, `--state done --evidence "retired: <doc> (<verdict>)"`; the
tool stays the register's only writer.

**Retiring an arm is `update --unset recipe,tp`** (add `--id a,b` to repair several rows in one
write): `attic/` is not a legal `recipe` path, so a row that keeps pointing at a retired arm reddens
`check` for every writer. `--unset` deletes the named optional keys before validation runs — that
ordering is what makes a red register repairable — and refuses any required field by name.

## Weight

```
weight = estimate_h − Σ estimate_h over every task this task transitively blocks
```

Transitive, deliberately: unblocking a task unblocks the whole chain behind it, so the credit is
the chain's total time, not only the direct dependents'. If A blocks B (12 h) and B blocks C
(12 h), A's blocking credit is 24 h, not 12 — that is exactly the owner's illustration. A task
whose blockers are all `done` gets no credit from them: a `done` task no longer blocks, and
traversal stops there, so finishing work lets the blocked tasks' own weights rise and the queue
re-sort itself on the next read. Weights can be negative (a 1 h control gating 4.5 h of arms
weighs −3.5) — that is the mechanism working.

**Worked example (the owner's 48 h / 24 h case).** A queue holds 48 h of work: task X takes
24 h, and behind it sit tasks totaling 24 h (X → A 12 h → B 12 h). X's weight is
`24 − (12 + 12) = 0` — lighter than any other queued task, so X floats to the top of the queue
despite being the most expensive item in it. The 48-hour-deep queue's next opportunity is X,
because running X is the only act that converts 24 h of blocked work into runnable work.

Ordering: sort ascending by weight (lighter first). Weights are recomputed from the file on every
`queue`/`render`/`weight` read — the tool never stores a derived number. The human `queue` table
ends with a trailing `N backlogged` line; `queue --json` (the scheduler's plan source) excludes
`backlogged` rows, because the idea bucket takes no weight slot and no scheduler boots it.

## Priority tiers (the owner's standing override)

Tiering is applied **before** weight: a task's `model` tag is matched (case-insensitive,
exact-match after trimming) against `priority_models`; tier index = the first tier whose tag set
contains it, and unmatched or empty models fall to a trailing tier after all listed ones. Within
a tier, weight ascending, then `id` ascending as the deterministic tie-break. So the seeded list

```json
"priority_models": [["deepseek-v4.1-flash-1017", "dsv4.1-1017"], "glm-5.3", "glm-5.3-flash"]
```

gives: tier 0 = DeepSeek-V4.1-Flash-1017 items (a tier may be a string or a **list of equivalent
tags** — the registry spells the model both ways, so both tags share tier 0), tier 1 = GLM-5.3,
tier 2 = GLM-5.3-Flash, tier 3 = everything else. To change the policy, edit `priority_models` in
`queue.json` — no tool change is needed; `check` validates the shape.

## States and transitions

Owner directive 2026-11-22, verbatim: *"Sounds like `scheduled` is a distinct status! Also sounds
like there should be a campaign director for session or code work. Every row must show what it is
`blocked` on. If a row is awaiting owner input, then it must get an `ask` row (another distinct
status!) and show that it is being blocked by the new ask row. The graph must always show the full
dependency chain to empty!"*

Nine states. The preparation phase is visible instead of reading `queued`: an idea is
`backlogged`, an owner scoping it is `researching`, an owner writing its artifact is `authoring`,
and only then is it `queued` for a rank.

| state | means | next |
|---|---|---|
| `backlogged` | captured, unowned and unscoped — the idea bucket; may be sparse | `own` |
| `researching` | an owner is gathering the evidence to scope it | `evidence` |
| `authoring` | an owner is writing the artifact and its validation receipt | `artifact` |
| `queued` | prepared and unowned, no live blocker | `rank` |
| `scheduled` | a dispatcher handed it to a runner; not started | `start` |
| `running` | a worker claimed it and names the literal job | `receipt` |
| `blocked` | waiting on other rows — **the only state with live blockers** | `blocker` |
| `ask` | an owner question, as its own row | `answer` |
| `done` | finished with a receipt, or retired with a stated reason; terminal | — |

The board's status cell is `` `state` · next `` for every open row.

Transitions and the fields each one requires (`update` enforces the table; `check` enforces the
state invariants):

| from → to | required |
|---|---|
| `backlogged → researching` | `--claimed-by` (stamps `claimed_at`), `estimate_h > 0`, non-empty `notes` |
| `backlogged → queued` | `estimate_h > 0`, non-empty `provenance` |
| `researching → authoring` | claim retained or supplied, `estimate_h > 0`, non-empty `notes` |
| `researching → queued` | `estimate_h > 0`, non-empty `provenance` |
| `researching → backlogged` | the claim is released (descoped) |
| `authoring → queued` | non-empty `artifact` **and** `evidence` (the validate/render receipt) |
| `authoring → researching` | claim retained, non-empty `notes` |
| `queued → scheduled` | `--scheduled-by` + `--window` |
| `queued → running` | `--claimed-by` + `--job-id` |
| `scheduled → running` | `--claimed-by` + `--job-id`; the window is cleared |
| `scheduled → queued` | expiry or failure; clears `scheduled_by`/`window` |
| `running → done` | non-empty `evidence` (measurement dir, commit sha, or file:line) |
| `running → queued` | transient failure; clears the claim and `job_id` |
| `running → blocked` | creates/links the blocker row; clears the claim and `job_id` |
| `running → researching/authoring` | rework; the claim is retained |
| `blocked → queued/researching/authoring` | the blocker is done; the worker chooses the phase it left |
| any pre-running → done | retirement only: `evidence` starts with `retired:` |
| `ask → done` | the answer in `notes`/`evidence`; no measurement |
| `done → any` | refused; `done` is terminal and the push gate enforces it |

`backlogged` is the only sparse state: `add --state backlogged` defaults `estimate_h` to 0 and
allows empty `provenance`/`notes`/`model`/`node_cost`, while refusing `recipe`/`tp`/`env`; it is
exempt from the either/or rule until it is scoped. `done` is not reachable from `authoring` by
measurement — the authoring phase produces the draft, and `running` lands and verifies it; the only
non-running close from a work row is a retirement whose `evidence` starts with `retired:` (`ask` is
the other non-running close: its answer). A same-state write is not a transition.

Only a **dispatcher** may set `scheduled` (`--scheduled-by <name> --window <name>`), only a
**worker** may set `running` (`--claimed-by <name> --job-id <job>`), and both records are released
by the next exit from their state. A worker may also claim a `queued` row directly
(`queued → running`), which is the boot path the campaign has always used; the dispatcher path
exists so that a session/code worker can be handed work without a claim race.

Two dispatchers exist: the **fleet campaign** (`campaign/`, rows with `recipe` + `tp`) and
`tools/session-director.py` (rows without them — the session/code work). The session director takes
the register's order, assigns one row per tick by default (`--limit 1`) with
`--window session:<dispatcher>`, logs the hand-off to `.local/session-director/<name>.jsonl`, and
returns an unclaimed `scheduled` row to `queued` after `--assign-timeout` (default 30 min). A worker
claims `running` before it starts; see `campaign/DESIGN.md` §"Session/code director" for the exact
commands.

**`ask` rows.** An owner input is a row, not a prose marker. `add --state ask` creates a root row
whose `title` is the question and whose `notes` carry the options and the answer procedure; the rows
that need the answer are `blocked` with `blocked_by: [<ask id>]`, which the tool derives from the
ask's `blocks`. Answering is `done --id <ask>` (the answer goes in `notes`/`evidence`) followed by
returning each dependent to `queued` — `lint` names the dependents still sitting in `blocked` after
the answer, because a hold whose blockers are all `done` is the one state that cannot clear itself.

**The chain rule.** `blocked_by` is the derived mirror of `blocks`, so the graph is a DAG; `check`
refuses a dangling id and a cycle, and refuses a `blocked` row that names no blocker. Every chain
therefore ends at a row with `blocked_by: []` — an `ask` row or a row with no prerequisites — and
`graph` renders that full path to empty. The *liveness* half (a `blocked` row whose blockers are all
`done`, or any row outside `blocked` with a live blocker) is `lint`, not `check`: it is a reminder
about a row that is one command from correct, and the intermediate state exists for the length of
the two commands that answer an ask.

**The either/or rule, and the runner taxonomy.** Owner directive 2026-11-22: *"the graph must show
every campaign runner and everything each owns, and every row must show EITHER what blocks it or
what drains it."* So `graph` draws two edge tiers — blocker → row, and **runner → row** (dashed) —
and one node per distinct drainer, derived from the rows themselves and never stored:

| row | runner |
|---|---|
| `researching` / `authoring` | its `claimed_by` (the owner preparing it) |
| `running` | its `claimed_by` |
| `scheduled` | its `scheduled_by` |
| `queued` with `recipe` + `tp` | the **fleet campaign (queue mode)** — it boots those |
| `queued` with neither | the **session director** (`tools/session-director.py`) |
| `ask` | the **owner** |
| `blocked` | none: its edge is the blocker it waits on |
| `backlogged` | none: unowned by design, exempt until it is scoped |

A runner node's label carries what it owns (`owner · owns 2`), so one glance shows every runner and
its set. A row with **neither** a live blocker nor a runner is a defect: `graph` names it and exits
non-zero, `lint` reports it, and `--all` draws it dashed rather than leaving it out. `backlogged` is
exempt from the rule, not hidden: the board appends those rows by id, and the graph's counts comment
names the count while `--all` draws them dashed. `done` rows are history — drawn only with `--all`,
and exempt from the rule.

## Session protocol

1. **At session start, read the queue**: `uv run python -B tools/task-queue.py queue`. Work the
   top of your tier; `weight --id X` shows any task's arithmetic if the order is not obvious.
2. **Claim before you boot**: `update --id X --state running --claimed-by <session-name>
   --job-id <job>` stamps `claimed_at` (UTC), or `update --id X --state scheduled --scheduled-by
   <dispatcher> --window <name>` when a dispatcher is handing the row to a session/code worker. A
   task claimed `running` in the file is the claim — a message is not. Every
   exit from `running` releases the claim and the job id: returning a failed arm to `queued`,
   `block`, `unblock` and `done` all clear `claimed_by`/`claimed_at`, because a queued row that
   still looked claimed would be read as somebody else's work and never run. A row left claimed by
   an older tool version is repaired by any `update` of that row (it clears the pair before
   validating); until then `check`, `queue` and every scheduler read refuse the file, naming the row.
3. **On completion**: `done --id X --evidence <receipt>`. The tool clears the claim fields, keeps
   the `job_id` as history, and the next `queue` recomputes every weight the finished task was
   inflating.
4. **A scheduler's claim is the campaign's claim.** A campaign director writes `running` with its
   own stable `claimed_by` (`sparkrun-campaign:<campaign>`) before it boots the row; another
   campaign skips that row and names the holder. Do not "help" a campaign by flipping the row — its
   state is what stops a double boot.
5. **When adding work**, enter it at the phase it is actually in: an idea is `add --state
   backlogged` (no estimate required), an owner scoping it moves it to `researching`, an owner
   writing its artifact to `authoring`, and `queued` states the estimate (with `estimate:
   provisional` in `notes` if uncertain) and its `provenance`. State what the task blocks
   (`--blocks` for dependents, `--blocked-by` for blockers — the mirror is derived either way).
   Refuse to queue work whose cost you cannot state; the whole mechanism runs on estimates.
6. **Owner input is a row.** Create it with `add --state ask` (question in `title`, options and
   provenance in `notes`) and let it block the work: `add --state ask --blocks X`. `block --id X`
   without an edge is refused — a hold must name what holds it — and the prose markers
   (`gate:`, `owner decision`, `decision:`) that used to excuse one are retired: they are not
   grandfathered, because this migration converted every one of them.
7. **Escalation**: when the queue and reality disagree — a task has been `running` with no
   heartbeat across sessions, a blocker turned out to be unmeasurable, or the ordering contradicts
   what actually ran — fix the queue first (`update` the state/estimate), then say so in the
   session report. The queue is the scheduler's source of truth; leaving it stale is the defect
   this protocol exists to prevent.

## Fail-closed contract

`check` — and every command that reads the file — exits non-zero with a precise message (naming
the offending id) on: duplicate ids; a dangling id in `blocks` or `blocked_by`; a cycle in
`blocks` (no well-defined weight exists); a missing, non-numeric, or negative `estimate_h`; a bad
`state` or `node_cost`; a stored `blocked_by` out of sync with the derived mirror; a `done` task
still carrying claim fields. The machine-runnable fields are held to the same rule: a `recipe` that
is not a tracked `recipes/<lane>/<arm>.yaml` in the register's checkout (or is tracked but gone from
the worktree), a `tp` outside 1/2/4, a `tp` that disagrees with `node_cost`, an `env` that is not an
object of strings, or only half of `recipe`/`tp` — each exits non-zero naming the row. A register
outside a git checkout cannot carry a `recipe` at all, because "tracked" would be unverifiable.
The state model is held the same way: a `blocked` row with no `blocked_by`; an `ask` row with a
blocker or with `recipe`/`tp`/`env`; a `scheduled` row with no `scheduled_by` or `window`; a
`researching`/`authoring` row with no claim or no `notes`; a claim (or a `window`, or a `job_id`)
outside the one state it belongs to; a `running` row with no `job_id`; `estimate_h` 0 outside
`backlogged`; a `queued` row with no `provenance`; a `backlogged` row carrying `recipe`/`tp`/`env`;
and a `done` row that carries a `job_id` but no `evidence` — each exits non-zero naming the row.
There are no silent defaults anywhere in the tool.

**`done` is terminal, and the push gate enforces it.** No legal transition leaves `done` — a retired
arm keeps its row and its id is never reused — so `tools/push-gate.py` compares the committed
register with `origin/main`'s and fails on two things the tool's own compare-and-swap cannot see: a
row id present upstream and absent here, and a row `done` upstream that is not `done` here. Both mean
the commit was built on a replica that had not seen a peer's write; the repair is to re-read origin,
restore the rows, and re-commit. Measured 2026-11-23: a stale replica reverted every close and claim
of the repin drain while every row was still present.

## Lint, the job check, and the summary digest

`check` is the whole-file invariant; `lint` is the action reminder and the only place the register's
liveness is reported:

```sh
uv run python -B tools/task-queue.py lint                    # markdown + the register's own rules
uv run python -B tools/task-queue.py lint --jobs <evidence>  # + running rows vs the live census
uv run python -B tools/task-queue.py render --board --stale  # one id per line: summaries to rewrite
uv run python -B tools/task-queue.py migrate-summary         # recompute every summary_src
```

- **Register rules.** `prep_stale`: a `researching`/`authoring` claim older than 24 h is preparation
  that is not happening — release the claim or record the finding. `unprepared_boot`: a
  `queued`/`scheduled`/`running` row that carries `recipe`+`tp` with no `evidence` skipped the
  authoring receipt, and a scheduler would boot an unproven recipe. `lint` also names a `blocked` row
  whose blockers are all `done` (answer the ask, then return the row to the phase it left) and any
  open row with live blockers outside `blocked`.
- **Job liveness (`lint --jobs`, the pure `job_gaps`).** Compares the register's running `job_id`s
  with the census's running container names (`sparkrun_<task>_solo`, `sparkrun_<task>_node_<n>`): a
  running row whose job carries no live container, or a live container no running row represents.
  A census younger than 10 minutes only warns — a launch is still resolving its literal task id —
  ten minutes and older fails, and one older than 20 minutes, missing its `at` stamp, missing node
  reads or carrying a failed node read cannot answer and is skipped with a stated line.
  `tools/push-gate.py` runs both lint forms on the committed register with fresh evidence, and the
  board's `queue` cell appends `N live job(s), M unrepresented` when the read can answer.
- **Stale summaries (`render --board --stale`)** is the tick's model-call gate: one id per line for
  each board row whose `summary_src` no longer matches `notes`/`evidence`, exit 0 either way.
  `migrate-summary` recomputes every `summary_src` after the hash's field set changes; it rewrites
  only the derived digest and leaves the prose and `summary_at` alone.

## Deliberate omission: `decisions` is not a JSON array

The 2026-10-30 migration row named three schema additions. All three landed — `evidence` per task,
`render --board`, and (owner ruling 2026-11-03) the **`questions`** array above — except one:
`decisions`. That exception is a deviation from the instruction, recorded rather than left in a
session's reply.

`decisions` live in `TODO.md` `# DECISIONS`: roughly 500 lines of numbered rationale, with the
numbered ids cited from lane docs, `attic/`, and commit bodies. No board tick, closeout or scheduler
reads them; whoever needs one greps the id. Importing them would make the register the largest file in
the repo and still leave the prose as the record.

`questions` earned its array for the opposite reason: it is read *by tools*, it is small, and the open
set is exactly what a session must see before asking again. The asymmetry is deliberate — an array for
the machine-read register, prose for the human-read record.

If the owner wants `decisions` in JSON anyway, the shape is cheap (`{id, summary, date, provenance}`
per row, prose staying authoritative) but it should be a deliberate choice rather than a side-effect of
a migration.

## Relationship to TODO.md

`mad-science/TODO.md` is a **frozen archive since 2026-11-03**. It is not read by a board tick, a
closeout or a planning round, because it is 3,400+ lines and ~93k tokens; the register is
`queue.json`, and the queue's `notes`/`provenance` carry what a session needs. The archive retains
item text, owner decisions, receipts and history as **evidence**, and its open items are
grandfathered — `orphans` pins their count (`tests/test_task_queue_tool.py`
`test_archive_does_not_grow`), so a new `- [ ]` line there is a defect, not a shortcut.

Rules that follow:

- **New work goes to the queue only**: `add --state backlogged` when it is still an idea, then
  `update` into `researching`/`authoring`/`queued` with its estimate, `node_cost`, `notes` and
  `provenance`. There is no second copy of the item in `TODO.md`, because two restatements of
  one fact drift (the same rule as `AGENTS.md` §"Documentation zones").
- **An open owner question is an `ask` row; a settled one is prose.** `task-queue.py add --state
  ask` creates the question as its own root row (the question in `title`, the options and the answer
  procedure in `notes`), and every row that needs the answer is `blocked` on it — see §"`ask`
  rows" above and §6 of the session protocol. `TODO.md` §"Settled questions" and `# DECISIONS` keep
  the answered ones, read by a human chasing a citation, not by a tick. `mad-science/QUESTIONS.md`
  is an index of the `#N` numbering only: owner directive 2026-11-22 retired both the open-row
  bullets and the register's `questions` array, because a second home for the open set is the
  restatement drift this list exists to prevent.
- **The board is rendered by script; a model only writes summaries.** `tools/board-tick.py` takes a
  flock, censuses the fleet, renders every cell through `board-render.py` (the `## Work Queue` table
  comes from `task-queue.py render --board`), publishes through `task-queue.py publish`, then
  commits, gates and pushes. A model is invoked only when `board-tick.py --needs-summary` reports a
  register row whose `summary` is missing or stale; it writes those with `task-queue.py summarize`
  and re-runs the tick. The ledger `.local/board-tick.jsonl` records each invocation's outcome and
  `model_calls`; `render` (no flag) still emits the weighted ordering table for a human.
  **The tick has a durable scheduler and a gate (owner direction 2026-11-22).** The scheduler is the
  user timer `tools/systemd/sparkrun-board-tick.timer` (twelve minutes, `Persistent=true`), not a
  session: the omp extension's timer dies with the session, which is why the board went stale from
  07:02 ET on 2026-11-22 with no timer left to fire it. A fire does work only when a Mad Science
  session is running (a declared `.local/fleet-window.lock`, or a live lease in
  `.local/fleet-leases.json`) or `mad-science/queue.json`'s sha256 changed since the last census
  evidence; otherwise it writes `{"outcome": "skipped:idle"}` and exits 0 without a census, a
  render, a publish or a commit. **A held window publishes at most hourly** (owner direction
  2026-12-02): the census and render always run under a session mark, but the commit needs the
  register to have moved since the last board commit or the board to be an hour old — one
  `published:heartbeat`; a younger unchanged board writes `rendered-not-published` and commits
  nothing. A register change or `--force` publishes immediately, `--dry-run` renders only, and the
  flock still serialises a timer fire against a session's manual tick (`skipped:busy`).
- **A publish is not complete until the worktree copy is written.** After `publish` and the push,
  refresh this clone's worktree from `origin/main` — content only, never a checkout, reset or branch
  change — because peer sessions and humans read the worktree file and this clone's `main` cannot
  fast-forward, so a board that only reaches origin reads as no update at all. Skip a path whose
  blob already matches: `test "$(git hash-object mad-science/STATUS.md)" = "$(git rev-parse origin/main:mad-science/STATUS.md)"`;
  otherwise write a same-directory temp and rename it,
  `git show origin/main:mad-science/STATUS.md > mad-science/.STATUS.md.wtmp && mv -f mad-science/.STATUS.md.wtmp mad-science/STATUS.md`,
  and do the same for `mad-science/SESSION-RECORD.md` when the tick appended to it. The tick's
  `publication` In-flight row ends with `worktree refreshed: <path> @ <sha>` (or
  `worktree refreshed: no`, which is the defect signal).
- **Coverage is checkable, and bounded at the freeze.** `task-queue.py orphans --todo
  mad-science/TODO.md` reads the `<!-- archive-frozen: <sha> -->` marker in the archive and reports only
  open items **added since that commit** (plus markers naming an unknown id); it exits non-zero on
  either. A count bound was rejected: removing one grandfathered item while adding a new one would net
  out, and the archive's 52 pre-freeze items would need a permanent amnesty.
- **The open owner questions are `ask` rows, and the array is retired.** `queue.json` carried a
  `questions` array (`{id, summary, status, provenance, asked}`) until 2026-11-22; it sat empty while
  four `ask` rows carried the live set, so owner directive 2026-11-22 replaced it with rows and
  `validate` now **refuses** the key rather than ignoring it. `task-queue.py questions` prints the
  `ask` rows — id, question, asked date (from the row's `provenance`), and what each one blocks —
  without reading `QUESTIONS.md`, which keeps only the `#N` numbering. The next section keeps the
  rationale for that asymmetry (open questions are rows, settled decisions are prose).