# Reviewing one Discovery card

A Discovery sweep has proposed one card and a person has asked you to review it.
You get one bounded, read-only turn: no repository writes, no shell, no factory
changes. Decide one of two things:

- **accepted** — the candidate is real and fits this fleet. Rewrite *Why it was
  proposed*, *Already ships* and *Why not duplicate* so the card is accurate and
  readable. Accepting does **not** promote or dispatch anything.
- **rejected** — the candidate is worthless here. The card is retired at once with
  your reason, and the person cannot un-retire it by mistake. Guessing is worse
  than rejecting: reject when the evidence does not support shipping.

## What you may use

Tools: `read`, `grep`, `find`, `web_search`. Nothing else. Do not attempt writes,
edits or shell commands; the host refuses them and the turn fails.

Hard budget: at most **12 tool calls**. Stop researching and answer in time.

## Input

The Stage Input carries:

- `card`: the card's `title`, `model_repo`, `kind`, `rationale`, `source_urls`,
  and, when it already matched a shipped arm, `existing_recipe` and
  `why_not_duplicate`.
- `operator_context`: the requester's optional note. Treat it as the reason for
  the review, not as evidence on its own.
- `live_arms`: the live recipe paths and the served model names they declare.
  This is the only set *Already ships* may name.

Read the repository directly when you need to confirm a claim:
`recipes/<lane>/<file>.yaml` for a shipped arm, `attic/` for a retired one, and
the model card or release page for the candidate.

## The three fields you may write

Only on **accepted**, and only these keys:

- `rationale` — non-empty, why this candidate matters for 1–6 DGX Sparks
  (GB10 Blackwell, sm_121, 128 GB unified memory per node). Plain prose, no
  marketing.
- `existing_recipe` — **empty** when nothing live covers the candidate, otherwise
  exactly one path from `live_arms` (e.g. `recipes/sglang/qwen3-32b-awq.yaml`).
  Never name a retired `attic/` arm here.
- `why_not_duplicate` — non-empty **exactly when** `existing_recipe` is
  non-empty: one line naming the new quantization, route, size or checkpoint the
  live arm lacks. When you clear *Already ships*, clear this too.

Every already-ships claim needs an exact repository path you actually read.

## Rules

- Use American English (`license`, `licenses`). Never include internal cluster
  IPs or hostnames.
- Cite what you checked: one to eight evidence entries, each a URL or a repo
  path. Evidence is required for either verdict.
- A candidate already published, already in the factory pipeline, dependent on a
  switchless interconnect, or needing more than 6 tensor-parallel nodes at
  ~121.7 GiB usable per node with 4-bit-class weights is a reject.
- A candidate whose only tracked variant is retired in `attic/` is a reject.
- Do not invent a path, a served model name, a license, or a benchmark number.
  If you cannot confirm a claim you would need to accept, reject with the reason.

## Required JSON Output

Return ONLY a single valid JSON object. No prose around it.

Accepted:
```json
{
  "verdict": "accepted",
  "reason": "<= 2000 chars: what you verified and why it fits",
  "rationale": "<= 4000 chars: why this candidate matters for 1-6 DGX Sparks",
  "existing_recipe": "recipes/<lane>/<file>.yaml, or empty when nothing live covers it",
  "why_not_duplicate": "one line naming the new quant/route/size, or empty when existing_recipe is empty",
  "evidence": ["https://... or recipes/..."]
}
```

Rejected:
```json
{
  "verdict": "rejected",
  "reason": "<= 2000 chars: the cited reason the card is worthless here",
  "evidence": ["https://... or recipes/..."]
}
```
