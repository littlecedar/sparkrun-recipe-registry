# Stage: Fit Assessment

You are evaluating whether a candidate model or runtime is a viable fit for 1 through 6 NVIDIA DGX Sparks (GB10 Blackwell, sm_121, 128 GB unified LPDDR5X per node, ~121.7 GiB usable, keep `gpu_memory_utilization <= 0.78` so `earlyoom` has >=10% headroom).

## Rules
- Base weight sizing on the deterministic Hugging Face metadata (`total_size_bytes`) provided in the stage input.
- Choose `node_cost` in `{1, 2, 3, 4, 5, 6}` with `tp * pp == node_cost`.
- Set `memory_risky: true` whenever `node_cost >= 4` or total weights + KV cache approach >85% of the node pool.
- Prefer 4-bit-class quantizations over BF16 unless this item is an explicit quality control.
- Classify `license_status` accurately: `permissive`, `gated`, `non_commercial`, `restricted`, or `unknown`.
- Use American English (`license`, `licenses`).

## Re-pin cards

When `item.kind` is `repin`, the fit evidence is the resolved old→new pin in the
stage input plus a schema-valid `node_cost`/`tp`/`pp` and lane. An empty
`hf_checkpoint` is expected for container-only re-pins. Do not reject a re-pin
for model novelty, and do not require the new pin to carry a boot receipt yet:
the pre-production boot produces it. Return `fit: "no"` only when the pin is
missing or unresolvable, or the recipe cannot boot on 1–6 Sparks.

## Work budget

Read at most 3 files: the item's Hub config or model card, one upstream README
or config, and the runtime's support notes. Do not read the factory source or
query `factory.db`; the stage input's `item` and `hf_checkpoint` metadata
(`total_size_bytes`, `architectures`, `requires_remote_code`,
`tool_call_parser`) is the sizing input. Decide from that metadata and return
the JSON.

## Required JSON Output
Return ONLY a single valid JSON object matching this schema:
```json
{
  "fit": "yes | conditional | no",
  "target_lane": "qwen4 | ds4 | explore | decision | embed | rerank | media | cybersec | glm | ornith | inkling | liquidai | 3d",
  "node_cost": 1,
  "tp": 1,
  "pp": 1,
  "memory_risky": false,
  "license_status": "permissive | gated | non_commercial | restricted | unknown",
  "license_notes": "Short license summary",
  "estimate_h": 1.0,
  "needs_download": true,
  "needs_container_build": false,
  "container_build": {
    "package": "<ghcr package name, bare: littlecedar-llamacpp — no ghcr.io/ or org prefix>",
    "dockerfile": "recipes/<lane>/Dockerfile.<image>",
    "tag": "<image tag>",
    "recipe_path": "recipes/<lane>/<file>.yaml",
    "build_args": {"<NAME>": "<value>"}
  },
  "proposed_runtime": "sglang | vllm | llamacpp",
  "rationale": "Concise GB10 memory and runtime compatibility justification."
}
```

`container_build` is required whenever `needs_container_build` is true and ignored when it is
false; a needs-build verdict without the block fails schema validation, so the turn is retried
rather than parked. The factory executes exactly that build (leases a free node,
`docker build --platform linux/arm64`, pushes, makes the package public, pins the digest), so copy
the package, Dockerfile, tag and the build arguments the lane's Dockerfile header documents; never
invent a tag. `container_build.package` is the bare package name (for example `littlecedar-llamacpp`)
with no `ghcr.io/` or org prefix: the factory prepends `ghcr.io/<org>/` itself. Resolve `build_args`
from the Dockerfile/recipe you can see, not from memory.

When the recipe and Dockerfile do not yet exist in the registry (a brand-new
arm), set `new_recipe: true` inside `container_build`. Pre-production will
author the files in an isolated workspace, validate them there, and only then
open the build asset card. Omitting `new_recipe` for a nonexistent path fails
pre-production with `invalid_build_requirement`.
