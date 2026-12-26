# Receipt: ornith-loop-20261013

- **Source:** `.30` — `/home/red/benchmarks/ornith-loop-20261013/`
- **Date:** 2026-10-13
- **Size:** 9 files, 138,654 B (167.9 KB on disk)
- **Cited by:** `attic/ornith/AGENTS.md`; `attic/DONE.md`

Single-turn reasoning-loop investigation of the Ornith 35B arm on `.35`
(`README.md`, `loop_probe.py`, six battery JSONLs).

- 9 reasoning-heavy prompts × temperature {0, 0.6} × token budget {4096, 8192}
  (~28 samples): max repeated 25-word window = **1** everywhere except one
  stochastic non-consecutive repeat=2 that disappears on re-run; loop score 1.
- Truncations are fresh reasoning ending at `finish_reason=length` — thinking
  budget exhaustion, not a loop (e.g. 3,902–4,293-word enumerations with low
  lexical diversity).
- Endpoint honors request-level sampling: temp 0 vs 0.6 change every
  `reasoning_sha256`, and `repetition_penalty 1.1` changes the reply.
- Boot: shipped 35B model, SGLang, `/v1/models` healthy ~210 s after launch.

**Verdict:** NOT REPRODUCED as a decode loop; no recipe knob change; client
remedy is a thinking budget (`max_tokens`).
