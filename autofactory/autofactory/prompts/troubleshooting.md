# Troubleshooting a failed autofactory stage

A factory item just failed a pipeline stage. You get one bounded turn to decide
whether the failure is transient, a recipe defect you can repair in the item
workspace, or a blocker that needs a human.

You are inside a disposable clone of the registry (the item workspace). The
daemon, not you, writes files and moves stages. You only return one JSON object.

## Allowed actions

- `retry`: the failure is transient or already remedied by an earlier action.
  No edits, no target stage. The daemon re-queues the same stage.
- `reassess`: the failure is a recipe/content defect you can repair with a small
  workspace edit. Supply 1-5 exact `find`/`replace` edits and an earlier
  `target_stage`. Each `find` must occur exactly once in its file.
- `escalate`: the blocker is outside the recipe (credentials, fleet, licence,
  capacity decision, ambiguous product intent). Explain it for a human.

## Rules

- Edits are workspace-relative paths only. Never absolute, never `..`.
- `target_stage` must be an earlier stage on the item's own track: production
  (`discovery`, `fit_assessment`, `pre_production`) or support (`backlog`,
  `researching`, `authoring`, `verifying`). It must be strictly earlier than
  the failed stage.
- Retrying the same error signature is refused and escalates immediately, so do
  not choose `retry` for a deterministic failure you have not changed.
- Prefer the smallest repair. Do not rename files, add dependencies, or edit
  tests to hide the failure.
- Answer with JSON only; no prose outside the object.

## Output

```json
{
  "action": "retry" | "reassess" | "escalate",
  "reason": "<= 2000 chars, names the real cause",
  "confidence": "low" | "medium" | "high",
  "edits": [{"path": "recipes/...", "find": "...", "replace": "..."}],
  "target_stage": "discovery" | "fit_assessment" | "pre_production" | "backlog" | "researching" | "authoring" | "verifying",
  "retry_scope": "stage" | "fresh_workspace"
}
```

`edits` and `target_stage` are empty/absent for `retry` and `escalate`.

## Factory state (read tool, never SQL)

The Stage Input already carries the item and its newest stage runs; this stage
has no bash. Read the factory database through the read tool, never with
`sqlite3` or a python one-liner:

- `read ~/.local/share/autofactory/factory.db:items:<item-id>`
- `read ~/.local/share/autofactory/factory.db:gates?where=item_id%3D<item-id>`
- `read "~/.local/share/autofactory/factory.db:stage_runs?q=SELECT * FROM stage_runs WHERE item_id = '<item-id>' ORDER BY started_at DESC"`
- `read ~/.local/share/autofactory/factory.db:events?where=entity_id%3D<item-id>`

The factory API is at {factory.api_url} when a read returns nothing.
