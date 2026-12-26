# Receipt: ifm-36b-20261018

- **Source:** `.30` — `/home/red/benchmarks/ifm-36b-20261018/`
- **Date:** 2026-10-18/19
- **Size:** 59 files, 399,457 B (577.5 KB on disk)
- **Cited by:** `attic/ifm/AGENTS.md`; `attic/ifm/NOTES.md`; `attic/DONE.md`

Bounded D2 + E6 gates for the withdrawn `IFM/K2-Horizon-MoVA-36B-A4B` sub-lane,
single node (`.35`), with the patched FP8 arm and its BF16 control.

- D2 numerics: BF16 and FP8+bf16-KV greedy probes pass all checks; FP8+fp8-KV
  returns the identical final line `ANSWER: 15:52 | 5h 50m | 12%` (its automated
  `travel_5h50` flag is false only because its step lines write `5h50m` without
  a space). Patch scores `state=C` exit 0 against the running container's
  `xllm.py`.
- E6 fp8-KV capacity: KV pool **535,513 tokens** (K/V 24.51 GB each;
  `max_running_requests=32`, `context_len=32768`, `available_gpu_mem=11.44 GB`);
  lane doc records 267,440 → 535,513 (2.00×) at an identical 52.6 GB footprint.
- House battery on fp8-KV (`max_tokens: 1200`): **36/37** (easy 19/19, hard
  17/18; miss `hard-rev`).
- d0 ladder (c1/c2/c5/c10): fp8-KV **18.36 / 33.28 / 48.51 / 66.73 t/s** vs
  auto-KV control **18.21 / 32.67 / 47.31 / 62.92**.
- Long-context probes vs auto-KV: ~+8 % at d28,672 and ~−5 % at d8,192 — the
  workdoc's modelled +25 % is falsified.
- Includes `arms/` recipe copies + `mods/patch-sglang-k2-horizon-fp8/` work
  copies and all `out/` logs/JSON.

**Verdict:** D2 PASS; E6 is a capacity win, not a throughput win.
