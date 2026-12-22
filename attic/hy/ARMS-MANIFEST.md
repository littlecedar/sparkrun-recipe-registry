# `attic/hy/` — archived Hy-lane recipes

Nothing here is served by the registry; `recipes/hy/` keeps the lane guide and the live arms. This directory
holds retired arms that already have a recorded verdict, kept tracked so the provenance stays resolvable
and the restore is one `git mv` away.

**Policy.** Recipes here are **frozen provenance**: do not retune them and do not clear a `sparkrun recipe
validate` warning by editing them, because `attic/` is outside the registry gate. To restore, `git mv` the
file back to `recipes/hy/` and delete its row here.

## Manifest

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `zz-hy4-flash-220b-bf16-thinking-tools-vllm.yaml` | vLLM `vllm/vllm-openai:hy4-flash@sha256:6b645bfb…` | Tencent Hy4-flash 220B BF16 TP=4 quartet arm (410.29 GiB weights, ~2.32 GiB KV ≈ 51k tokens); authored 2026-11-20 | not measured — never booted; superseded by the boot-verified NVFP4 TP=2 sibling (`recipes/hy/zz-hy4-flash-220b-nvfp4-tp2-vllm.yaml`: house 37/37, needle 3/3, ladder c1 22.6 / c10 38.6 t/s) | — |

*Archived 2026-12-22 as superseded/no-longer-relevant. License: Tencent Hy License 1.0, covered by the owner's 2026-11-20 ruling (`#86`) that the terms do not apply to our use; the route verdict stays in `recipes/hy/README.md`.*
