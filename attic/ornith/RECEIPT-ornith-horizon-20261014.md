# Receipt: ornith-horizon-20261014

- **Source:** `.30` — `/home/red/benchmarks/ornith-horizon-20261014/`
- **Date:** 2026-10-14
- **Size:** 38 files, 1,074,658 B (1.2 MB on disk)
- **Cited by:** `attic/ornith/AGENTS.md`; `attic/ornith/NOTES.md`; `attic/DONE.md`

Long-horizon agentic re-investigation of the Ornith 35B quality report
(`agentic_horizon_probe.py`, `.31`, shipped 35B recipe; plus a 9B cross-scale boot).

- Six arms (temp 0.6 / 1.0 ± presence_penalty 1.5, 16k/32k budgets, 12–20 turns,
  24–60 calls): per-message 25-word-window repeat max 5, and every window with
  repeat ≥3 is the model re-listing the provided requirement set; no session
  repeat loop; cross-turn 8-word overlap max 0.71; reasoning grows (e.g. 63 →
  638 words); no `finish_reason=length`; plans 15/3, 17/2, 15/1, 12/0 valid/invalid.
- House battery this boot: **37/37** (19/19 easy + 18/18 hard, no flakes).
- Needles: 32k 3/3 and 128k 3/3; native 262,144 2/3 at 64 tokens — the d50 miss
  passes at 256 tokens (reasoning-before-answer budget artifact). 9B arm at 32k
  is 0/3 at 64 tokens, same artifact, worse.
- Serve log: spec decode engaged, mean accept len **3.267** over 702 decode
  batches; endpoint honors request-level sampling.
- Includes raw JSONL traces, summaries, `quality.json`, needle JSONs, serve log.

**Verdict:** bounded null — no decode loop reproduced on the long-horizon
workload; the visible symptom is verbosity/thinking-budget, not repetition.
