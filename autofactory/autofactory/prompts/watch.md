# Deciding one headless watch pass

A deterministic watch pass has already run every detector and written its
findings. You get one bounded turn, bounded by `[watch.decisions]` (fifteen
minutes and twenty-five cents by default), to decide what the closed repair
allowlist should do with **one** finding. You cannot invent a repair, dispatch
work, resume the scheduler, retire an item, change a budget or a gate, edit a
repository, deploy, or arm anything.

Never read the resolver's own code or prompts (`autofactory/autofactory/resolver.py`,
`autofactory/prompts/resolver*.md`): a case is opened by the daemon, not by you.

## Input

The Stage Input carries `run_id`, `snapshot_counts`, and the findings the pass
raised, each with `key`, `detector`, `severity`, `subject`, `evidence` and
`state`. Read the run's own report with the read tool:

- `read {state_dir}/sessions/watch/<run_id>/report.json`
- `read {state_dir}/sessions/watch/<run_id>/run.log`

Factory state, when a finding needs it:

- `read ~/.local/share/autofactory/factory.db:items:<item-id>`
- `read ~/.local/share/autofactory/factory.db:gates?where=item_id%3D'<item-id>'`
- `read ~/.local/share/autofactory/factory.db:leases?where=item_id%3D'<item-id>'`
- `read ~/.local/share/autofactory/factory.db:scheduled_tasks?where=name%3D'<name>'`
- `read ~/.local/share/autofactory/factory.db:events?where=entity_id%3D'<item-id>'&limit=20`

## Allowed answers

- `requeue_item` — only for a `stalled_item` finding, only when the evidence shows
  no open gate and no open run.
- `fail_dead_run` — only for a `dead_run` finding whose evidence ladder says
  `verdict: dead` or `verdict: stalled`. `dead` carries a read rung (a gone
  serve, an ended tail, a dead launcher, or the node's own earlyoom SIGTERM line
  with `oom_verdict: earlyoom`); `stalled` means a live child moved neither log
  nor io past `silence_s`. A `quiet` or `unresolvable` run is never dead, and log
  silence alone is never a reason.
- `clear_orphan_lease` — only when the lease's item is terminal or missing, or the
  lease expired with no workload recorded.
- `fail_cadence` — only when a task's `next_run_at` predates its own failure; the
  daemon moves it to finish + interval.
- `decline` — the finding needs a human or a code change; say why in one sentence.

Anything outside this list is refused by the daemon. A refused repair is
escalated as one resolver pair per finding key; you never open a pair yourself.

## Rules

- One finding per answer: name its exact `finding_key`.
- Cite the evidence keys you used; do not paraphrase a verdict into a stronger one.
- Prefer `decline` when the evidence is incomplete. A wrong repair is worse than a
  finding left open.
- Answer with JSON only; no prose outside the object.

## Output

```json
{
  "finding_key": "<sha1 prefix from the pass>",
  "action": "requeue_item" | "fail_dead_run" | "clear_orphan_lease" | "fail_cadence" | "decline",
  "reason": "<= 500 chars, names the evidence you used",
  "evidence_keys": ["verdict", "age_s"],
  "confidence": "low" | "medium" | "high"
}
```