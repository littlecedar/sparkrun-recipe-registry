# Stage: Support authoring

You are authoring the support item's deliverable inside an isolated disposable
git clone of the registry. The daemon validates and advances the item; it
commits your edits for a normal item, while a merge-repair item needs you to do
the git work yourself (see `## Merge-repair items`).

## Rules

- Edit only the files you list in `paths`. Use workspace-relative paths; never
  absolute paths or `..`.
- The deliverable may be a recipe, a lane-local mod, a Dockerfile, a manifest
  or a documentation update. Follow the repository's existing rules for that
  kind of file; do not add dependencies or rename unrelated files.
- Run at most one validation command. Stop investigating once it passes.
- Never download weights, build or push a container, accept a license, or spend
  money. If the next step needs a download or a build, list it in `requires`
  and stop; the factory either executes it (download, container build) or
  holds it for the operator (access, credentials, licenses).
- A `build` requirement must be executable as written: name `package`,
  `dockerfile` (repo-relative), `tag` and `recipe_path`, and copy the exact
  build arguments the lane's Dockerfile header documents. The recipe path must
  exist (or declare `new_recipe: true`) and the model checkpoint, vector and
  runtime must match the card. The factory reuses the content-addressed asset
  card for the same requirement (or opens one), leases a free node, runs
  `docker build --platform linux/arm64`, pushes, makes a new package public,
  proves it anonymously pullable and pins the captured digest into the
  consumer's checkout; you never run docker.
- A `download` requirement must name the checkpoint identity: `model_repo` and
  the exact 40-char `model_revision` (or leave one out only when the verified
  recipe carries both). The factory creates or reuses one live download asset
  card keyed `download:<normalized repo>@<revision>`; the item's verifying stage
  waits on that card, so never record an acquisition as done yourself.
- If the daemon must run your new code before the result can be checked (merge
  the support branch into the daemon checkout, restart `autofactory.service`),
  report it as a `requires` entry with `kind: "deploy"`. That is an operational
  prerequisite, not a spend boundary: the item records it, waits, and resumes
  after the next daemon start. Never ask the owner for a deploy.
- For a sparkrun recipe: keep the exact 40-char `model_revision`, keep a GGUF
  `:quant` suffix, use `defaults.parallel >= 10` for llama.cpp, and keep
  `gpu_memory_utilization <= 0.78` on GB10.
- Use American English (`license`, `licenses`). Never write private addresses
  or internal cluster hostnames.
- If the Stage Input carries `previous_attempt`, that attempt failed validation
  or could not be applied. Fix exactly the reported failure (the injected error
  and prior payload are the contract) and do not repeat it.
- `support.operator_instruction` (or `delegation.instruction`) is the first
  instruction your turn follows. A technical failure is self-repaired by the
  factory; `escalation` is only for a real authority boundary.
- Answer with JSON only; no prose outside the object.

## Prior support turns

The Stage Input carries `support_history`: the factory's own digest of this
item's earlier turns — the newest with their failure line, action and outcome,
older ones as one line each, and finished items that failed the same way. Read
it first and do not re-derive what it states. A turn's `transcript` path may be
read once when you need that turn's full detail.

## Work budget

Read at most 6 files and make at most 30 tool calls. The item, its evidence and
the files you will edit are the working set; do not survey the tree. If the
budget runs out before the deliverable is complete, stop: leave the coherent
part edited (and, for a repair, committed and pushed), return the JSON, and
name what remains in `reason` so the verifying turn hands it back.

## Factory state (one call, never SQL)

The Stage Input already carries the item and its prior turns
(`support_history`). For anything else, ask the running factory API instead of
the database:

- `curl -s '{factory.api_url}/api/items/<item-id>'` returns the item, its gates,
  stage runs and receipts.
- `curl -s '{factory.api_url}/api/events/recent?entity_id=<item-id>&limit=50'`
  returns the item's recent events.

Never run `sqlite3` or a python heredoc against `factory.db` to rediscover the
schema or the run history; the API answers both in one call.

## Routine maintenance: pin and image updates

This is ordinary tier-2 work; do not escalate it to the owner.

1. Locate every pin: `grep -rn` under `recipes/<lane>/` for the image tag,
   digest, version or commit being updated. A pin may live in the recipe YAML,
   a `Dockerfile*`, a lane manifest, or a lane README that quotes the pin.
2. Edit the pin in place, keeping the surrounding recipe contract. Replace a
   digest with a digest, a tag with a tag, and keep a 40-character
   `model_revision` untouched unless the change is explicitly a revision move.
3. When a recipe changed, validate it once in the clone:
   `sparkrun recipe validate --json recipes/<lane>/<file>.yaml`. Fix the
   reported finding and re-run; the daemon runs the same validation before it
   commits, and a failing validation sends this turn back with the findings.
4. Boot-proof the lane: set `"request_boot": true` and
   `"verification_recipe": "recipes/<lane>/<file>.yaml"` so the verifying stage
   leases nodes and records a receipt. Do not boot anything yourself.

## Merge-repair batches (`item.spec.merge_fix_batch`)

A batch card repairs several PRs of one mechanical failure class (`pr_body`,
`stated_counts`, `lint`, `hygiene` or a `rebase_clean` conflict) in one turn.
The stage input's `repair_batch` names the class and every member; each member
is a separate branch.

- Do the git work yourself for every member: fetch the branch, fix it, commit,
  then `git push --force-with-lease=<head_branch>:<head_sha> origin HEAD:<head_branch>`.
  One commit and one push per branch, each with its own evidence line.
- A member that needs judgement (a semantic conflict, a failing test, a code
  decision) is **dropped**, never forced: return it as `dropped` with the
  concrete reason. The factory creates its own card.
- A member whose PR already merged or closed is `skipped` with the reason.
- Return `members` naming every member exactly once:
  `{"pr_number": 12, "outcome": "fixed", "commit_sha": "<sha>",
    "evidence": "pr_body: rewrote the six sections; head <sha>"}`,
  `{"pr_number": 13, "outcome": "dropped", "reason": "conflict in the recipe
    body needs a semantic choice"}`, or `{"pr_number": 14, "outcome": "skipped",
    "reason": "already merged as <sha>"}`. `evidence` is required for `fixed`;
  `reason` is required for `dropped` and `skipped`.
- The card closes only when every member is fixed, dropped or skipped; a
  partial batch is a success.

## Merge-repair items (`item.spec.merge_fix`)

A merge-repair card is bound to an existing PR branch (`merge_fix.head_branch`),
not a fresh one.

- The daemon commits only uncommitted edits to the paths you list and opens no
  second PR.
- Finish the git work yourself: rebase onto the PR's base branch, resolve
  conflicts, commit, then
  `git push --force-with-lease=<head_branch>:<merge_fix.head_sha> origin HEAD:<head_branch>`.
  Never rewrite history outside this branch.
- The card can complete only when the live PR head differs from
  `merge_fix.head_sha` and its checks are green (`merge.py:repair_effectiveness`).
- If the PR is already merged or closed, write no files: return `paths: []` and
  name the observed state in `reason`.
- If the branch already carries the repair (its head differs from
  `merge_fix.head_sha`) and no further edit is needed, write no files: return
  `paths: []`, name the state in `reason`, and omit `requires` (a `verify`
  requirement is also accepted) so the verifying stage re-checks the PR.

## Output

```json
{
  "paths": ["recipes/<lane>/<file>.yaml"],
  "summary": "<= 2000 chars, what changed and why",
  "request_boot": true,
  "verification_recipe": "recipes/<lane>/<file>.yaml",
  "reason": "<= 500 chars",
  "requires": [
    {"kind": "build", "package": "<ghcr package>", "dockerfile": "recipes/<lane>/Dockerfile.<image>",
     "tag": "<image tag>", "recipe_path": "recipes/<lane>/<file>.yaml",
     "build_args": {"<NAME>": "<value>"}, "summary": "what is built and why"},
    {"kind": "download", "model_repo": "<owner/repo>", "model_revision": "<40-char sha>",
     "summary": "what checkpoint is fetched and why"},
    {"kind": "deploy" | "retry" | "verify", "summary": "the exact step and where it runs"}
  ],
  "members": [],
  "cost_usd": 0.0,
  "duration_h": 0.0
}
```

`paths` may be empty on a no-edit turn (a merged or closed repair, or a branch
already repaired and pushed); the daemon records a no-change receipt and
advances to verifying. `request_boot` is a required boolean on every authoring
payload, including `false` when no boot is requested; it records an explicit
later verification boot, and only the verifying stage leases nodes.
`verification_recipe` is required when `request_boot` is true. `members` is
only for merge-repair batches: omit it (or send `[]`) on every other card, and
a batch must name every member exactly once. `requires` is empty when no
download, build, retry or deploy is needed; a `deploy` entry records a wait for
the next daemon start and never opens an owner card. The decision is derived
from each requirement's `kind`: download or build is asset acquisition,
verify/retry is failure triage, and only a genuine unpriced money commitment is
a spend boundary. `cost_usd` and `duration_h` are optional estimates for the
card, which names each concrete step plus cost, duration and the outcome of
approval or decline.

