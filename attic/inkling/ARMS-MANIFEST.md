# `attic/inkling/` — archived Inkling recipes and mods

**What this is.** Arms retired from `recipes/inkling/`, kept **tracked** as provenance: receipt ids and measured cells stay resolvable after the shipped rows leave. Archived recipes are frozen and not runnable.

## Operator-directed lane prune (2026-12-16)

Operator directive **ViBoard t163**: keep the pi-adapted Inkling-2-Mini arm and the single best non-pi-adapted arm, and retire the other four. The four arms carried fresh 2026-12-13 receipts inside the 7-day in-work window of the workstation's factory DB, while the clean-environment ranked list at the base (the form CI evaluates, with no local DB receipts) ranks them for retirement.

The kept non-pi arm is `inkling-2-mini-nvfp4-dflash2-sglang.yaml`: on the shared 2026-12-13 GB10 harness (2048-token prompt / 128-token decode, two legs, ten samples per rung), it won every decode rung with all five quality axes at 1.0:

| arm | C1 t/s | C2 t/s | C5 t/s | C10 t/s | receipt |
|---|---:|---:|---:|---:|---|
| **nvfp4-dflash2-sglang** (kept) | **54.4** | **80.6** | **132.6** | **191.7** | `rcpt-04d307726cb6` |
| rightnow-dflash2-vllm | 50.9 | 69.0 | 89.4 | 100.8 | `rcpt-ec551842d33d` |
| nvfp4-dspark-sglang | 41.9 | 59.4 | 99.3 | 150.0 | `rcpt-c043d3868930` |
| q4km-llamacpp | 39.8 | 55.1 | 65.0 | 43.0 | `rcpt-270594b1be08` |
| nvfp4-dflash2-vllm | 16.3 | 25.1 | 40.6 | 53.2 | `rcpt-f0867e21e7d6` |

- `recipes/inkling/inkling-2-mini-nvfp4-dflash2-vllm.yaml` — stock-vLLM DFlash2 sibling, authored and dominated on the 2026-12-13 harness (receipt `rcpt-f0867e21e7d6`, healthy/clean, C1 16.3 t/s). Retired 2026-12-16.
- `recipes/inkling/inkling-2-mini-nvfp4-dspark-sglang.yaml` — vendor day-0 DSPARK SGLang route; booted 2026-11-29 and measured again 2026-12-13 (receipt `rcpt-c043d3868930`, healthy/clean, C1 41.9 t/s), superseded by the kept DFlash2 SGLang arm. Retired 2026-12-16.
- `recipes/inkling/inkling-2-mini-q4km-llamacpp.yaml` — Q4_K_M llama.cpp route; booted 2026-11-29 and measured 2026-12-13 (receipt `rcpt-270594b1be08`, healthy/clean, C1 39.8 t/s), superseded by the kept DFlash2 SGLang arm and the kept pi-adapted llama.cpp arm. Retired 2026-12-16.
- `recipes/inkling/inkling-2-mini-rightnow-dflash2-vllm.yaml` — RightNow-Mini config wrapper over base weights with the prepared IncoAI DFlash2 drafter; booted 2026-12-02 and measured 2026-12-13 (receipt `rcpt-ec551842d33d`, healthy/clean, C1 50.9 t/s), superseded by the kept DFlash2 SGLang arm. Retired 2026-12-16.
- `recipes/inkling/mods/rightnow-drafter-prep/` — lane-local pre-exec mod that prepared the RightNow drafter; moved here with the RightNow arm. Guarded by `tests/test_rightnow_drafter_prep_mod.py`.

## Declined update tombstone

- `attic/inkling/zz-declined-inkling-2-mini-exl3-3.03bpw-abliterated.yaml` — archival tombstone for update finding `6f54f81cd9eb` (`SourceHat-Labs/Inkling-2-Mini-EXL3-3.03bpw-abliterated`), declined 2026-12-16; not a runnable arm.
- `attic/inkling/zz-declined-inkling-2-mini-8q-rco-gptq.yaml` — archival tombstone for update finding `9373c1ba0328` (`Wa1k3r/Inkling-2-Mini-8Q-RCO-GPTQ`), declined 2026-12-16; not a runnable arm.
- `attic/inkling/zz-declined-inkling-2-mini-mlx.yaml` — archival tombstone for update finding `6a4d30a1471b` (`Xylolabs/Inkling-2-Mini-MLX`), declined 2026-12-16; not a runnable arm.
- `attic/inkling/zz-declined-hemma-inkling-2-mini-v0.6.yaml` — archival tombstone for update finding `0313e74f1578` (`naiss-se/hemma-inkling-2-mini-v0.6`, seeded sha `76239c140501913862fe4d2eacda302fdeab0604`), declined 2026-12-16; not a runnable arm.
- `attic/inkling/zz-declined-shardiolabs-inkling-2-mini-nvfp4-fp8.yaml` — archival tombstone for update finding `0f0bfe0c3300` (`shardiolabs/Inkling-2-Mini-NVFP4-FP8`, observed sha `c10f4071be987fb638a5363bdc48f4f01b10a309`), declined 2026-12-17; not a runnable arm.
- `attic/inkling/zz-declined-inkling-2-mini-gguf.yaml` — archival tombstone for update finding `38f0faf6a012` (`johnlockejrr/Inkling-2-Mini-GGUF`, observed sha `6426df8aee9418e291d1251748eff93c505ccf36`), declined 2026-12-17; not a runnable arm.
- `attic/inkling/zz-declined-inkling-2-mini-hadrian-aether.yaml` — archival tombstone for update finding `3ef84ef3cb66` (`HadrianLabs/Inkling-2-Mini-Hadrian-Aether`, observed repo sha `35aa566d2cb2e096b100d0bfeca3256494da0736`), declined 2026-12-17; not a runnable arm.
- `attic/inkling/zz-declined-sourcehat-inkling-2-mini-exl3-8.6bpw-abliterated.yaml` — archival tombstone for update finding `0feefecc0d6c` (`SourceHat-Labs/Inkling-2-Mini-EXL3-8.6bpw-abliterated`, observed sha `a6fb48e75d402028642f17506b325bb6aa933ca1`), declined 2026-12-16; not a runnable arm.
- `attic/inkling/zz-declined-mkurman-inkling-2-mini-llama-prune-38.yaml` — archival tombstone for update finding `dde2f0427fa2` (`mkurman/Inkling-2-Mini-llama-prune-38`, observed sha `453fce6330f9f45c6ceaa13a898e2381025a80df`), declined 2026-12-18; not a runnable arm.
- `attic/inkling/zz-declined-inkling-2-mini-llama-prune-38-text.yaml` — archival tombstone for update finding `543194136efa` (`mkurman/Inkling-2-Mini-llama-prune-38-text`, observed sha `0edbb7fc2f107ecfc5125e2649f7464b67b0de62`), declined 2026-12-18; not a runnable arm.
- `attic/inkling/zz-declined-inkling-2-mini-elvez-nvfp4-gguf.yaml` — archival tombstone for update finding `4922c83a6afc` (`elvezjp/Inkling-2-Mini-ELVEZ-NVFP4-gguf`), declined 2026-12-16; not a runnable arm and never booted.
- `attic/inkling/zz-declined-hemma-inkling-2-mini-v0.7.yaml` — archival tombstone for update finding `1971d4f062ac` (`naiss-se/hemma-inkling-2-mini-v0.7`), declined 2026-12-16; not a runnable arm.
- `attic/inkling/zz-declined-palimpsest-inkling-2-mini-nvfp4.yaml` — archival tombstone for update finding `dc5902d9bbc2` (`palimpsest-ai/Inkling-2-Mini-palimpsest-NVFP4`), declined 2026-12-16; not a runnable arm.

## Retirement batch `retire-abac56e6a401` (2026-12-21)

Operator-selected retirement batch `retire-abac56e6a401`; each line is the authoritative ranked row (score · evidence · verdict · model GB · family) and the batch provenance.

- `recipes/inkling/zz-inkling-2-small-nvfp4-thinking-tools-tp4-vllm.yaml` → `attic/inkling/zz-inkling-2-small-nvfp4-thinking-tools-tp4-vllm.yaml` — 51.4 · 2026-12-13T12:59:36.774260Z · verdict failed · 0.0 GB · Inkling-2-Small. Retired 2026-12-21 in batch `retire-abac56e6a401`.
