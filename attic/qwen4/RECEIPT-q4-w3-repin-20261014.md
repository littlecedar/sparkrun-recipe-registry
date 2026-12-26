# Receipt: q4-w3-repin-20261014

- **Source:** `.30` — `/home/red/benchmarks/q4-w3-repin-20261014/`
- **Date:** 2026-10-14
- **Size:** 4 files, 342,252 B (356.4 KB on disk)
- **Cited by:** `attic/qwen4/AGENTS.md`; `attic/qwen4/status/W3-QUALITY-EVAL-STATUS.md`

W3 quality battery on the re-pinned Qwen4 TP=2 survivor
(`local-inference-lab/Qwen3.8-Flash-Next-NVFP4`, revision `6c01ac378d22…`,
`repeat: 3`, `max_tokens: 1024`, seed 20261014).

- `w3-repin.json`: **113/114 = 99.1 %**, stable-pass **37/38**, one flaky task
  (`qa-code-06`); per-category 24/24 arith, 23/24 code, 18/18 false-premise,
  24/24 instr, 18/18 recall, 6/6 verbatim.
- `w3-repin-RACED-superseded.json` (superseded concurrent run): 96.49 %,
  stable 34/38, flaky `qa-code-06`, `qa-recall-04/05/06`.
- `serve.log` / `serve2.log`: SGLang TP=2 with `--revision 6c01ac378d22…`,
  `max_running_requests 24`, `context_len 262144`, bf16 KV pools **1,651,520**
  and **1,688,896 tokens** (9.45/9.66 GB + 0.79/0.81 GB K/V).

**Verdict:** the re-pinned survivor measures 37/38 stable-pass; same
instrument read the earlier labquant/RadixArk checkpoints 37/38 vs 35/36.
