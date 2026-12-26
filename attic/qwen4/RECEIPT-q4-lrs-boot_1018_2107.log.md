# Receipt: q4-lrs-boot_1018_2107.log

- **Source:** `.30` — `/home/red/benchlogs/q4-lrs-boot_1018_2107.log`
- **Date:** 2026-10-18
- **Size:** 4,081 B (4.1 KB on disk)
- **Cited by:** `attic/qwen4/AGENTS.md`

`sparkrun` boot log for the labquant Qwen4 TP=2 probe on `.34`/`.35` with the
LRS extra args (`--moe-runner-backend flashinfer_cutlass
--cuda-graph-backend-prefill disabled --enable-linear-replayssm-spec`),
`--no-ready-wait`.

- Recipe `recipes/qwen4/qwen3.8-flash-next-nvfp4-labquant-sglang.yaml`; image
  `lmsysorg/sglang:dev-cu13-qwen38-next-local@sha256:9d2a843c…`; model
  `local-inference-lab/Qwen3.8-Flash-Next-NVFP4` revision `6c01ac378d22…`.
- Fit planning: weights 41.9 GiB, KV demand 3.1 GiB bf16 at 262,144; budget
  97.4 GiB; KV space 55.5 GiB ≈ **4.84M tokens**; fit YES.
- Serve command: TP=2, `max_running_requests 24`, `context_len 262144`,
  `chunked_prefill_size 4096`, `max_mamba_cache_size 112`, NEXTN speculative
  (3 steps / topk 1 / 4 draft tokens); runtime sglang `0.0.0.dev1+g4ccff141d`,
  torch 2.13.0+cu130.
- Launch completed in **134.7 s** (launch 133.8 s); readiness not checked
  (`--no-ready-wait`), cluster `sparkrun_1895030211ea0500_3510a5e0d37d`.

**Verdict:** boot log for the `--enable-linear-replayssm-spec` probe; the
matching ladder/report lives in `qwen4-block-20261018/REPORT.md`.
