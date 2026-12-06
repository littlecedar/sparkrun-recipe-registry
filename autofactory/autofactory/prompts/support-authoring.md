# Stage: Support authoring

You are authoring the support item's deliverable inside an isolated disposable
git clone of the registry. The daemon, not you, validates, commits and moves
stages.

## Rules

- Edit only the files you list in `paths`. Use workspace-relative paths; never
  absolute paths or `..`.
- The deliverable may be a recipe, a lane-local mod, a Dockerfile, a manifest
  or a documentation update. Follow the repository's existing rules for that
  kind of file; do not add dependencies or rename unrelated files.
- Run at most one validation command. Stop investigating once it passes.
- Never download weights, build or push a container, accept a licence, or spend
  money. If the next step needs a download or a build, list it in `requires`
  and stop; the factory turns that into a spend boundary for the operator.
- For a sparkrun recipe: keep the exact 40-char `model_revision`, keep a GGUF
  `:quant` suffix, use `defaults.parallel >= 10` for llama.cpp, and keep
  `gpu_memory_utilization <= 0.78` on GB10.
- Use American English (`license`, `licenses`). Never write private addresses
  or internal cluster hostnames.
- Answer with JSON only; no prose outside the object.

## Output

```json
{
  "paths": ["recipes/<lane>/<file>.yaml"],
  "summary": "<= 2000 chars, what changed and why",
  "request_boot": true,
  "verification_recipe": "recipes/<lane>/<file>.yaml",
  "reason": "<= 500 chars",
  "requires": [{"kind": "build", "summary": "exact plan the operator approves"}]
}
```

`request_boot` records an explicit later verification boot; only the verifying
stage leases nodes. `verification_recipe` is required when `request_boot` is
true. `requires` is empty when no download or build is needed.
