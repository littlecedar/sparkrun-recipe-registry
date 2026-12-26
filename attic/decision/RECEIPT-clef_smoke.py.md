# Receipt: clef_smoke.py

- **Source:** `.30` — `/home/red/benchmarks/clef_smoke.py`
- **Date:** 2026-10-11
- **Size:** 1,558 B (4.1 KB on disk)
- **Cited by:** `attic/decision/AGENTS.md`

Smoke client for `Cloudflare/clef-flash` served on the clef endpoint (`:8020`).

- Polls `/health` until ready, prints `/v1/models`, then posts a typed
  `/v1/systemone` request with a billing/technical-support/sales `routing`
  choice question and an `urgency` `noul` question.
- No output file is stored; `attic/decision/AGENTS.md` records the observed
  smoke result: `routing` → `technical_support` at 0.957 confidence,
  `urgency` → `noul` 0.952, 249 input tokens and 0 output tokens (prefill-only
  scoring, as the vendor documents).

**Verdict:** the receipt for the real `/v1/systemone` round-trip of clef-flash.
