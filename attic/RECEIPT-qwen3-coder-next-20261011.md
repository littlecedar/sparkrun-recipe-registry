# Receipt: qwen3-coder-next-20261011

- **Source:** `.30` — `/home/red/benchmarks/qwen3-coder-next-20261011/`
- **Date:** 2026-10-11
- **Size:** 3 files, 30,426 B (41.0 KB on disk)
- **Cited by:** `attic/DONE.md`

Decode-triage measurement of `Intel/Qwen3-Coder-Next-int4-AutoRound`
(`qwen3-coder-next-int4-autoround-vllm.yaml`, 1 node, TP=1).

- C1 decode: **71.72 ± 0.20 t/s @ d0**, 68.79 ± 0.44 mid, **67.77 ± 0.05 @ d8192**.
- `decode-triage.json/.csv/.yaml` carry the full per-run values and the recipe
  surface.
- Lane doc notes the recipe needed `--default-chat-template-kwargs
  '{"enable_thinking": false}'` so short replies do not land in the reasoning
  channel with `content: null`.

**Verdict:** the lane's fastest decode at the time (2.1× the DFlash2 arm).
