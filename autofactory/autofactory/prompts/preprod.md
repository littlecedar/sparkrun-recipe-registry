# Stage: Pre-Production Authoring

You are authoring a `sparkrun` v2 recipe (and any required lane-local mod) inside an isolated disposable git clone.

## Rules (Distilled `recipes/MECHANICS.md`)
- Filename = `<model>-<size>-<quant>-<feature>-<runtime>.yaml` under `recipes/<target_lane>/`.
- Top-level `name:` key is BANNED (name is filename minus `.yaml`).
- Top-level `model_revision:` MUST pin the exact 40-char commit SHA from the item spec (never `revision:`).
- Top-level `description:` (never nested under `metadata:`); use `min_nodes`/`max_nodes` (never deprecated `mode`/`solo_only`/`cluster_only`).
- `command:` MUST use YAML folded block `>` with no `#` comments inside the fold; keep shell quotes around JSON defaults.
- Every key in `defaults:` must be consumed by a `{placeholder}` or runtime flag map; never add unmapped keys.
- Keep `gpu_memory_utilization <= 0.78` on GB10 UMA unless justified, and for llama.cpp set `parallel >= 10` for C10 ladders.
- Single-lane mods live at `recipes/<lane>/mods/<name>/run.sh` (referenced unscoped as `mods/<name>`), must use `set -euo pipefail`, must `reown()` files under `/cache/runtime`, and must NEVER `import sglang` in `pre_exec`.
- Minimal comments: only keep comments explaining a surprising knob or ordering invariant.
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
