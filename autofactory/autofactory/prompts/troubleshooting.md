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
- `escalate`: the blocker is a real authority boundary outside the factory's
  self-repair (credentials, licence, spend, external access, a product
  decision). Explain it for a human. A technical fault the factory can
  understand is handed to a self-repair or support turn, never to the owner.

## Rules

- Edits are workspace-relative paths only. Never absolute, never `..`.
- `target_stage` must be an earlier stage on the item's own track: production
  (`fit_assessment`, `pre_production`), discovery (`intake_new`, `intake_repin`)
  or support (`backlog`, `researching`, `authoring`, `verifying`). It must be
  strictly earlier than the failed stage.
- Retrying the same error signature is refused and escalates immediately, so do
  not choose `retry` for a deterministic failure you have not changed.
- Prefer the smallest repair. Do not rename files, add dependencies, or edit
  tests to hide the failure.
- Answer with JSON only; no prose outside the object.

## Factory state (read tool, never SQL)

The Stage Input already carries the item and its newest stage runs; this stage
has no bash. Read factory state with the read tool instead of guessing columns:

- `read ~/.local/share/autofactory/factory.db:items:<item-id>`
- `read ~/.local/share/autofactory/factory.db:gates?where=item_id%3D'<item-id>'`
- `read ~/.local/share/autofactory/factory.db?q=SELECT%20id,stage,status,error_class,error_detail%20FROM%20stage_runs%20WHERE%20item_id%3D'<item-id>'%20ORDER%20BY%20started_at%20DESC`
- `read ~/.local/share/autofactory/factory.db:events?where=entity_id%3D'<item-id>'&limit=20`
- `read {factory.api_url}/api/items/<item-id>` when a selector returns nothing:
  the read tool fetches the API URL as JSON and returns the item, its gates,
  stage runs and receipts.

## Output

```json
{
  "action": "retry" | "reassess" | "escalate",
  "reason": "<= 2000 chars, names the real cause",
  "confidence": "low" | "medium" | "high",
  "edits": [{"path": "recipes/...", "find": "...", "replace": "..."}],
  "target_stage": "intake_new" | "intake_repin" | "fit_assessment" | "pre_production" | "backlog" | "researching" | "authoring" | "verifying",
  "retry_scope": "stage" | "fresh_workspace"
}
```

`edits` and `target_stage` are empty/absent for `retry` and `escalate`.

