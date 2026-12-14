# qwen4 receipt digest

Frozen receipt evidence. `gc-sweep` appends one line per retired receipt before
the receipt row and its artifact tree are deleted; never rewrite a line here,
because the delete phase verifies each line's bytes against `origin/<base>`
before it removes anything.

## Arm

- `rcpt-0f33a18ee31c` item `item-22d20aaa8886` run `run-4ffc9fecb583` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot boot_failed, unmeasured
- `rcpt-1ca1f593f4a6` item `item-22d20aaa8886` run `run-fe88e5ca5748` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot dead, unmeasured, ttr 108.5s
- `rcpt-c4d7b5907786` item `item-22d20aaa8886` run `run-a141527175d7` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot boot_failed, unmeasured
- `rcpt-f796bd7ff277` item `item-22d20aaa8886` run `run-1ce118f89d69` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot stalled, unmeasured, ttr 1358.1s
- `rcpt-b92664b5aeeb` item `item-22d20aaa8886` run `run-f6371e3f7e54` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 679.4s, prefill_rows_excluded 0, total_records_seen 0, max_tokens 4096
- `rcpt-6fdb465ee57e` item `item-22d20aaa8886` run `run-a17442b663f4` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 846.3s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-0bb6213fa036` item `item-22d20aaa8886` run `run-3e125615b3ef` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot healthy, unmeasured, ttr 661.3s
- `rcpt-545cb1699047` item `item-22d20aaa8886` run `run-b88de613b90d` 2026-12-08 [arm] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot healthy, unmeasured, ttr 522.5s
## Support items

- `rcpt-1620c11ba140` item `item-a997ee256e7f` run `run-e65b4df3fc13` 2026-12-08 [support] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot stalled, unmeasured, ttr 1416.3s
- `rcpt-0cb321f60166` item `item-61d757f7b47a` run `run-cb50845f4527` 2026-12-08 [support] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot stalled, unmeasured, ttr 1362s
- `rcpt-456edbf8ac38` item `item-a997ee256e7f` run `run-ea3c11b73aec` 2026-12-08 [support] `recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml`: boot stalled, unmeasured, ttr 1451.9s
