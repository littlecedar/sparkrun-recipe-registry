# QUESTIONS — the index of the owner-question record (2026-10-22; migrated 2026-11-22)

**Open owner questions are `awaiting_approval` items in autofactory.** Owner directive 2026-11-22:
an owner input is a row — the question in `title`, the options and the answer procedure in `spec`,
and every row that needs the answer blocked on it. Since 2026-12-06 the live work record is
the live factory — now **autofactory-temporal** (`/home/siv/src/autofactory-temporal`; the legacy
autofactory board was `http://127.0.0.1:8420/board/`); `mad-science/queue.json` is frozen
provenance, archived in `autofactory-temporal/docs/legacy/mad-science-queue/queue.json`. This file
is an **index**, not a register: it holds no open rows.

- read the open set (legacy autofactory path as recorded): `./autofactory/bin/autofactory queue list --status awaiting_approval --track support`
- create one: `POST /api/items` with `track=support`, `status=awaiting_approval`, and the question
  in `title` (`queue add` has no `--status`/`--spec` flag)
- answer one: `./autofactory/bin/autofactory queue reassess <ask-id> --stage done --status done
  --reason "<answer>"` (or `queue cancel` to retire it); the dependency edges then stop blocking,
  because `get_unresolved_blockers` treats only `done`/`retired` stages as resolved.

**Settled questions live in `TODO.md` §"Settled questions"** with the answer and rationale verbatim,
and `# DECISIONS` holds the decisions taken. Numbering is stable across all three, so a citation such
as `QUESTIONS.md #9` still resolves for a question that has since settled.

The `questions` array the tool used to read is retired with this migration: `validate` refuses the
key, because two homes for the open set is the restatement drift `QUEUE.md` §"Relationship to
TODO.md" exists to prevent.

## Where the rows went

| # | question | now |
|---|---|---|
| #85 | Who deleted the production fence over `.31`–`.34` at `2026-11-17T08:06:52Z`, and was it owner-authorized? | frozen register row `ask-fence-deletion-authorization` (done), migrated 2026-11-22 |
| #88 | Which license class does `meta-models/Muse-Glimmer-30B` get — an Apache-2.0 grant with a separate acceptable-use policy? | frozen register row `ask-muse-glimmer-license-class` (done), migrated 2026-11-22 |
| #89 | MiniMax-H3's territorial license and recipe authoring / R&D | settled — `TODO.md` §"Settled questions", `## Owner ruling 2026-11-22 — MiniMax-H3's territorial license does not reach recipe authoring or R&D` |
| #86, #87 | the two license classes raised 2026-11-20 | settled — `TODO.md` §"Settled questions", `## Owner ruling 2026-11-20 — both license classes ruled not applicable` |
| #84 | the ERNIE-5.5-Flash-Base license class (2026-11-11 survey round) | settled — `TODO.md` §"Settled questions", `## Owner answer 2026-11-11 — ERNIE license class` |
| #69–#83 | the 2026-11-09 batch | settled — `TODO.md` §"Settled questions" |
| #1–#68 | the 2026-10-21/22 rounds | settled — `TODO.md` §"Settled questions" |

The two dated corrections the old status table carried are settled facts now recorded in the rulings
they cite: the 2026-11-09 freeze lift (`## Owner directive 2026-11-09 — TP4 unfrozen, TP1/TP2 only
via TP4`) and the 2026-11-12 DINOv3 acceptance (`## Owner ruling 2026-11-12 — DINOv3 accepted, two
eval-only arms authorized`). Nothing here is read by a tick, a guard or CI; it exists so the numbers
resolve.

## Migrated to autofactory (2026-12-06)

The five open asks moved from `queue.json` to `awaiting_approval` items, `spec.legacy_row` naming
the frozen row; four rows stay blocked by a real dependency edge:

| ask item (= frozen row id) | blocks |
|---|---|
| `ask-kolibri-sm121-port` | `kolibri-sm121-sparse-kernels` |
| `ask-ling-nextn-path` | `bailing-nextn-draft-init` |
| `ask-pin-cve-b-sglang-authoring` | `pin-cve-b-sglang` |
| `ask-pin-cve-c-vllm-authoring` | `pin-cve-c-vllm` |
| `ask-campaign-mt-hy-mt3-30b-a3b` | — (closed `done`: moot, hy-mt3 shipped) |
