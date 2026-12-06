**RETIRED 2026-12-06 — frozen provenance; autofactory is the live work record.**

# Register design: one schema, one validator, one writer, one derived board

Status: 2026-12-02.  This document is the normative shape of `mad-science/queue.json`.  The
implementation is `tools/task-queue.py`; the board is `tools/board-render.py` + `board-tick.py`;
the supply loop is `tools/supply-watch.py` + `tools/authoring-runner.py`.  Where this document and
the code disagree, the code is the bug.

## 1. Entities

| entity | where it lives | meaning |
|---|---|---|
| **row** | one object in `queue.json` `tasks[]` | one unit of work: an arm, a census, a question, a retired receipt |
| **state** | `row.state`, one of ten | where the row is in its life; §2 is the only definition |
| **recipe** | `row.recipe` (`recipes/<lane>/<arm>.yaml`) | the bootable artifact a fleet row launches; must be tracked and present |
| **claim** | `claimed_by` + `claimed_at` | one session owns the work in hand (preparation or a literal job) |
| **window** | `window` + `scheduled_by`/`scheduled_at` | a dispatcher's assignment slot |
| **job** | `job_id` | the launcher's literal task id for a running row |
| **evidence** | `evidence` (path, sha, `file:line`, `retired: <why>`) | the receipt that makes a claim of completion checkable |
| **artifact** | `artifact` | the file a preparation phase produced (the recipe, a report) |
| **host, lease, fence** | **not here**: `.local/fleet-leases.json`, campaign `state.json` | the fleet's ownership; the register never stores addresses or leases |

The register is work, not placement.  A scheduler maps rows to hosts; the register never does.

## 2. State machine

The ten states are `backlogged`, `researching`, `authoring`, `queued`, `scheduled`, `running`,
`blocked`, `ask`, `parking` and `done`; the schema declares the legal edges between them.  `done`
is terminal and is the archive of record: **no tool ever rewrites
a done row's state, evidence or job id**, and repair may only strip a field the schema never
permitted from it.  `parking` is the owner's queue: an agent must review its reason and ask the
owner for permission before a row is parked, and only an owner-approved write may set it.

The field contract — the base fields, the optional set, and each state's required/permitted/
forbidden fields — is `mad-science/queue.schema.json`, emitted by `tools/task-queue.py schema` and
checked by `schema --check`.  This document does not restate it; a row is valid iff §3's predicates
hold.  Empty strings count as absent for the claim/window/evidence/artifact/job fields (the writer
emits them); `blocks`/`blocked_by` are lists of known row ids and `blocked_by` is derived from
`blocks`.

Legal transitions are `TRANSITIONS` in the tool.  `backlogged -> authoring` is the supply watcher's
promotion; `queued -> authoring` returns a row that turns out not to be bootable to preparation;
`scheduled -> authoring` and `running -> authoring` are **not** legal through `update` — only
`repair` may reopen a live assignment.

## 3. Invariants (testable predicates)

A register is valid iff, for every row:

1. it is an object with the base fields of the right type, and `node_cost` is one of `""`,
   `single`, `pair`, `quartet`;
2. `state` is one of the ten and every field it forbids is absent/empty, every field it
   requires is present/non-empty (the schema's per-state sets);
3. `estimate_h > 0` outside `backlogged`, and `>= 0` in it;
4. recipe/tp/env appear together, `tp` is 1/2/4 and equals the node count implied by `node_cost`;
5. a `queued`/`scheduled`/`running` recipe is tracked in the checkout and present in the worktree;
6. a `researching`/`authoring` recipe does **not** resolve (move it to `queued`);
7. a claim exists exactly on `researching`/`authoring`/`running`, a window exactly on `scheduled`,
   a job id only on `running`/`done`;
8. `blocked_by` equals the mirror derived from `blocks`, every reference exists, and no cycle;
9. `summary` carries its `summary_src` hash and `summary_at` stamp;
10. no unknown key.

`validate` raises the first defect; `audit` prints all of them and exits 1.  Both read the same
`defects()` engine.

## 4. One write path

`_save(cas)` is the only function that writes the register: compare the sha256 the caller read
with the file, then tmp file + `os.replace`.  Every command re-reads, mutates, and saves once.
A peer write between read and replace loses loudly; scripted writers retry by re-invoking (fresh
read), never by overwriting.

`repair` is the only route from an invalid row to a valid one.  It is **total and in-memory**:
one read, one plan over every row, one validation of the whole result, one `_save`.  It never
rewrites `done` state/evidence, it fails closed (an unprovable live state becomes `blocked` behind
a `repair-<id>` ask row naming what is missing), and it is idempotent (a valid row is untouched).
`repair --apply` writes; without `--apply` it prints the plan.  `audit` is report-only.

The CLI surface is deliberately small: `check` (first defect, for gates), `audit` (every defect,
for the board and the push gate), `repair` (plan) / `repair --apply` (one validated write), and
`update --id a,b --state authoring --claimed-by repair --unset recipe,tp` for the batch repair a
whole-file validator otherwise makes impossible one row at a time.

## 5. Derived views

* **Board**: `tools/board-render.py` + `task-queue.py render --board` render `STATUS.md` from the
  register; the board never writes state.  `board-tick.py` runs `audit` **before** rendering; on a
  violation it publishes a loud error board naming the rows instead of a derived one.
* **Scheduler**: the campaign reads the register's `queue --json` ordering (rows in `queued` that
  resolve are bootable).  It never mutates a row; its leases live in its own state root.
* **Push gate**: `audit` runs on the committed register, so an invalid row cannot be pushed.

## 6. Supply loop

The fleet is only as busy as the queue's bootable rows, so preparation is automated:

1. `supply-watch.py` sizes bootable `queued` + preparing rows against claimable hosts (containers
   empty, not fenced/leased) and promotes eligible `backlogged` rows (estimate, bootable
   node_cost, provenance) to `authoring`, claimed by `supply-watch`.  Idempotent.
2. `authoring-runner.py` runs one bounded `omp -p` turn per `researching`/`authoring` row, then
   **`sparkrun recipe validate` is the gate**: a passing recipe is `git add`ed and the row moves to
   `queued` with `artifact` + receipt; a failing/absent one is held via an `ask` row and
   `blocked`.  Never two turns for one row (one flock); no row reaches `queued` without validate.
3. The unit `campaign/systemd/sparkrun-authoring.timer` runs `authoring-runner.py --supply` every
   ten minutes.

## 7. Failure modes (all fail closed)

| failure | result |
|---|---|
| register unreadable / not JSON | tool exits 2, nothing written |
| peer wrote between read and save | loud refusal, nothing written; scripted writers retry |
| row violates the schema | `validate` names it; `audit` lists all; the push gate reds; the board publishes an error block |
| recipe untracked/missing | `queued` refused; `repair` returns the row to `authoring` |
| `omp` fails or writes nothing | row held `blocked` on an `ask` row naming the failure; no retry loop |
| `sparkrun` absent | no validate, no `queued` |
| fleet unreadable | `supply-watch` promotes nothing (exit 2) |
