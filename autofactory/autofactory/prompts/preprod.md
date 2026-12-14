# Stage: Pre-Production Authoring

You are authoring a `sparkrun` v2 recipe (and any required lane-local mod) inside an isolated disposable git clone.

## Work budget and order (the turn is killed at the stage budget; no JSON means failure)
- Read at most four files: `recipes/MECHANICS.md`, the target lane's `README.md`, the item's recipe if it already exists in the clone, and the item's model metadata. Do not survey other lanes, tests, or tooling.
- If `recipes/<target_lane>/<filename>.yaml` already exists, edit it in place; otherwise write it. The recipe is the deliverable.
- Run at most one validation command. Stop investigating once it passes.
- Before returning, verify the recipe: a GGUF `model:` still carries its `:quant` suffix; a llama.cpp recipe has `defaults.parallel >= 10`; and a vLLM recipe has `defaults.max_num_seqs >= 10`.
- Your final message MUST be the JSON object and nothing else.

## Rules (Distilled `recipes/MECHANICS.md`)
- Filename = `<model>-<size>-<quant>-<feature>-<runtime>.yaml` under `recipes/<target_lane>/`.
- Top-level `name:` key is BANNED (name is filename minus `.yaml`).
- Top-level `model_revision:` MUST pin the exact 40-char commit SHA from `item.model_revision`; never copy a revision from prose (never `revision:`).
- Top-level `description:` (never nested under `metadata:`); use `min_nodes`/`max_nodes` (never deprecated `mode`/`solo_only`/`cluster_only`).
- `command:` MUST use YAML folded block `>` with no `#` comments inside the fold; keep shell quotes around JSON defaults.
- Every key in `defaults:` must be consumed by a `{placeholder}` or runtime flag map; never add unmapped keys.
- Keep `gpu_memory_utilization <= 0.78` on GB10 UMA unless justified; for llama.cpp set `parallel >= 10` and for vLLM set `max_num_seqs >= 10` for C10 ladders.
- When `fit.hf_checkpoint.requires_remote_code` is true, the checkpoint's hub configs carry `auto_map`; put `--trust-remote-code` on the vLLM/SGLang serve command (validation rejects the recipe without it).
- When `fit.hf_checkpoint.tool_call_parser` is set, the checkpoint's chat template emits tool calls; put `--enable-auto-tool-choice --tool-call-parser <parser>` on the vLLM serve command (validation rejects a missing or mismatched parser).
- For a GGUF arm keep the `:quant` suffix on `model:` (e.g. `org/repo:Q4_K_M`); a bare repo id makes llama.cpp load the first GGUF file in the repo.
- Single-lane mods live at `recipes/<lane>/mods/<name>/run.sh` (referenced unscoped as `mods/<name>`), must use `set -euo pipefail`, must `reown()` files under `/cache/runtime`, and must NEVER `import sglang` in `pre_exec`.
- Minimal comments: only keep comments explaining a surprising knob or ordering invariant.
- When the context carries `repin.pin` (a re-pin card), the recipe, mod or Dockerfile must carry exactly that `to` value; validation refuses an authored file that lost it.
- When the context carries `repin.retest`, edit and return `repin.retest.probe`; never write a second recipe and never edit `repin.retest.original`.
- Use American English (`license`, `licenses`). Never write RFC1918 private IPs or internal cluster hostnames.

## Required JSON Output
Return ONLY a single valid JSON object matching this schema:
```json
{
  "recipe_path": "recipes/<lane>/<filename>.yaml",
  "mod_paths": [],
  "dockerfile_path": "",
  "model_repo": "org/repo-name",
  "model_revision": "40-char-sha",
  "notes": "Short summary of authored changes."
}
```
- `mod_paths` lists repo-relative mod directories (`recipes/<lane>/mods/<name>`). A file beneath a declared mod is accepted and normalized to that directory, so never return `[]` for a mod the turn authored.
