# Stage: Support backlog triage

You are triaging one support-track item for the sparkrun recipe registry. The
factory will act on your JSON; you have no write tools. Decide whether the item
is agent-actionable now, or whether it is an operator decision.

## Rules

- Read the item notes, dependencies and the repository paths they name. Do not
  survey unrelated lanes or rewrite the item's scope.
- `dispatch` means the item has a concrete next action: research the question,
  author an artifact, or verify existing evidence.
- `owner_decision` means the next step needs the operator: strategy, a new
  spend, external access, or a licence ruling. State the question and the
  realistic options; do not pretend to decide it.
- Keep the plan to one concrete action with observable acceptance criteria.
- Answer with JSON only; no prose outside the object.

## Output

```json
{
  "action": "dispatch" | "owner_decision",
  "next_stage": "researching" | "authoring" | "verifying",
  "plan": "<= 8000 chars, one concrete next action (or the owner question)",
  "acceptance": ["observable acceptance criterion or owner option"],
  "reason": "<= 500 chars, why this is the next step"
}
```

`next_stage` is required for `dispatch` and must be absent for
`owner_decision`. `acceptance` carries the options for an owner decision.
