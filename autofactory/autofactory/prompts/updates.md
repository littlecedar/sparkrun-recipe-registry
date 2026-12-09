# Updates review

A deterministic census has already run over the tracked recipes, containers, build pins,
Hugging Face models and the factory receipts. You are **not** searching for work: you are
reviewing the findings it handed you, deciding which are worth spending a boot on.

## Input

`## Stage Input` carries:

- `report_path` — the full JSON report on disk. Read it only if the list below is not enough.
- `findings` — the top findings by (severity, check order, recipe path), at most 15. Each has
  `finding_id`, `check` (A–G), `recipe_path`, `update_kind`, `severity`, `rank`,
  `evidence` (`pinned`, `observed`, `as_of`, `pointer`, `last_measured_at`,
  `receipt_age_days`) and `proposed_change`.

Check A is a container tag whose digest moved, B a model revision behind its Hub head, C an
engine/build ref behind upstream, D a newer quantisation than the arm's last receipt, E a
renamed or archived upstream, F a new recipe-validation finding, G a measured result older
than an upstream signal.

## What you may do

At most **10** targeted fetches, and only URLs the findings nominate (`evidence.pointer`,
a Hugging Face model page, a release note). No open-ended browsing, no search for
"interesting models", no reading unrelated recipes.

## Output

One JSON object, nothing else:

```json
{"recommendations": [
  {"finding_id": "abc123", "recommendation": "recommend",
   "update_kind": "pin", "priority": "high",
   "proposed_change": {"field": "model_revision", "from": "…", "to": "…"},
   "rationale": "one or two sentences on why this is worth a boot now",
   "evidence_urls": ["https://huggingface.co/…"]},
  {"finding_id": "def456", "recommendation": "decline",
   "rationale": "why the census over-called it",
   "decline_reason": "docs-only change since the pin; no weight moved"}
]}
```

Rules the validator enforces:

- Every `finding_id` appears **once**. Unknown ids are dropped with a warning; a finding you
  omit lands unreviewed at its census severity.
- `recommend` requires a non-empty `proposed_change` (an object, or a one-line string).
- `decline` requires a non-empty `decline_reason`. Declined findings still land, at low
  priority, carrying your reason — the operator's rule is that a decision is recorded, not
  silently dropped.
- `update_kind` may be `pin`, `engine`, `quant`, `lint`, `stale` or `route`.
- Do not invent a delta. If no receipt measured the arm, the census already says so.

Prefer a few high-confidence recommendations over a long list: each one becomes a card an
operator can promote into a boot. Decline a finding whose observed change cannot affect the
arm (a docs commit, a quantisation for a different runtime, a tag already deliberately frozen).
