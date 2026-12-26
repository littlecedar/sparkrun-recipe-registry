# Receipt: qwen4-solo-20261010

- **Source:** `.30` — `/home/red/benchmarks/qwen4-solo-20261010/`
- **Date:** 2026-10-10
- **Size:** 2 files, 44,182 B (53.2 KB on disk)
- **Cited by:** `attic/DONE.md`

Single-node W3 quality battery on the two new Qwen3.8-Flash-Next-NVFP4 solo
arms (`repeat: 1`, `max_tokens: 1024`).

- `solo-sglang-w3.json`: RadixArk snapshot `7b719225…` on `.35`, **38/38 =
  100 %** (`stable_pass 38/38`, no flakes).
- `solo-vllm-w3.json`: `local-inference-lab/Qwen3.8-Flash-Next-NVFP4` on `.34`,
  **38/38 = 100 %** (`stable_pass 38/38`, no flakes).
- Both records include per-category summaries and per-task replies; n=1 is
  saturated and cannot discriminate the checkpoints.

**Verdict:** both solo arms pass the W3 battery 38/38; no discrimination at n=1.
