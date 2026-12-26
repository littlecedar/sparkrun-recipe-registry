# Receipt: teb-clef-durable

- **Source:** `.30` — `/home/red/benchmarks/teb-clef-durable/`
- **Date:** 2026-10-11
- **Size:** 2 files, 423,130 B (430.1 KB on disk)
- **Cited by:** `attic/decision/AGENTS.md`

Durable copy (from reaped `/tmp`) of the `tool-eval-bench` v2.8.0 Decision
Models Benchmark for `Cloudflare/clef-flash` (snapshot `8b2e5fd1…`, SGLang,
max model length 262,144).

- Accuracy **70.3 % (1406/2000 decisions)**, KL from gold 0.209, Brier 0.111,
  ECE 0.016, completion 100 %, 0 decision errors.
- Dataset: LocalLLaMA/typed-decisions test split (`e039ebffcc28`); 400 cases,
  81.5 s, 347,873 input tokens, all questions of a case in one request.
- Tool rating ★★ above its prior baseline (prior 47.0 %; teacher
  self-agreement 73.5 %).
- Files: the 417 KB per-question report markdown and `teb_clef.log` console log.

**Verdict:** the official clef-flash decision benchmark score, kept because
`/tmp` is reaped.
