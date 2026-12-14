# explore receipt digest

Frozen receipt evidence. `gc-sweep` appends one line per retired receipt before
the receipt row and its artifact tree are deleted; never rewrite a line here,
because the delete phase verifies each line's bytes against `origin/<base>`
before it removes anything.

## Arm

- `rcpt-6d43b8797b82` item `item-016b4c31e323` run `run-b48d076545ce` 2026-12-08 [arm] `recipes/explore/inkling-2-mini-nvfp4-flare.yaml`: boot preflight_failed, unmeasured
- `rcpt-f4f44634fe6a` item `item-bb448b2fe358` run `run-f3e80b192080` 2026-12-09 [arm] `recipes/explore/hy-mt3-30b-a3b-q4km-translation-llamacpp.yaml`: boot boot_failed, unmeasured
- `rcpt-a3e0186cf1a2` item `item-bb448b2fe358` run `run-1222148cb388` 2026-12-09 [arm] `recipes/explore/hy-mt3-30b-a3b-q4km-translation-llamacpp.yaml`: boot launcher_exited, unmeasured, ttr 1.5s
- `rcpt-778826d1bf55` item `item-21aac34a2d2b` run `run-89578a81015d` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot dead_candidate, unmeasured, ttr 134.5s
- `rcpt-9d32e254d671` item `item-21aac34a2d2b` run `run-de7f5b5cefd1` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot dead_candidate, unmeasured, ttr 134.3s
- `rcpt-236d13e7b009` item `item-21aac34a2d2b` run `run-f375dccebd90` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot dead, unmeasured, ttr 688.8s
- `rcpt-6bec0bd2f03a` item `ling-lingsante-3.1-flash-mxfp4` run `run-7c09596cd76a` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot boot_failed, unmeasured
- `rcpt-1ddc776c65a6` item `ling-lingsante-3.1-flash-mxfp4` run `run-c939c2040c04` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot boot_failed, unmeasured
- `rcpt-c39eb9589383` item `item-21aac34a2d2b` run `run-edd5bff735a0` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 527.4s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-c84d4fc76a19` item `item-d47ca51b363a` run `run-a897ceaf8c0a` 2026-12-08 [arm] `recipes/explore/ternary-bonsai-2.5-27b-q2_0-multimodal-llamacpp.yaml`: boot healthy, oom clean, measured, ttr 23.7s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-52d6f0c6ad00` item `item-21aac34a2d2b` run `run-a2836a101ba6` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 495.3s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-6da6594cedfc` item `ling-lingsante-3.1-flash-mxfp4` run `run-01ec44cec37c` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot healthy, oom clean, unmeasured, ttr 903.4s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-aadd9764424e` item `item-21aac34a2d2b` run `run-e3ef90e8a337` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 418s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-a5eb2ad49da5` item `item-21aac34a2d2b` run `run-17a950fe6df0` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 430.2s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-60c174f6261f` item `ling-lingsante-3.1-flash-mxfp4` run `run-ff924693f4c8` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot healthy, oom clean, unmeasured, ttr 1055.6s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-0c9cfc4bb4f0` item `item-21aac34a2d2b` run `run-575379ad537c` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 406.2s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-57caaf1ea239` item `item-21aac34a2d2b` run `run-5f73cc79ccbc` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 443.4s, prefill_rows_excluded 0, returncode 1, total_records_seen 0, max_tokens 4096
- `rcpt-22f966e34eae` item `ling-lingsante-3.1-flash-mxfp4` run `run-2ec185acebcd` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot healthy, oom clean, unmeasured, ttr 893.8s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-001ddddbc9cb` item `explore-kolibri-1.1-fp8` run `run-4ecb09d38e94` 2026-12-08 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot preflight_failed, unmeasured
- `rcpt-84cf521db70b` item `item-21aac34a2d2b` run `run-a0ef69ee0f10` 2026-12-08 [arm] `recipes/explore/nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml`: boot healthy, oom clean, unmeasured, ttr 483.4s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-ec966a925bed` item `explore-kolibri-1.1-fp8` run `run-cb1a48ecbfb2` 2026-12-08 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot preflight_failed, unmeasured
- `rcpt-420c0ce602e1` item `explore-kolibri-1.1-fp8` run `run-e92cd92feffd` 2026-12-08 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot healthy, unmeasured, ttr 765.1s
- `rcpt-126f3b6759d3` item `ling-lingsante-3.1-flash-mxfp4` run `run-1fe16ca48efb` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot healthy, unmeasured, ttr 894.7s
- `rcpt-7aa2eac455da` item `explore-kolibri-1.1-fp8` run `run-9193e9942e5c` 2026-12-08 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot healthy, unmeasured, ttr 711.7s
- `rcpt-728eb61780da` item `ling-lingsante-3.1-flash-mxfp4` run `run-de8819036cd6` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot healthy, unmeasured, ttr 929.6s
- `rcpt-31f77c9d9675` item `ling-lingsante-3.1-flash-mxfp4` run `run-b5e7925640c6` 2026-12-08 [arm] `recipes/explore/lingsante-3.1-flash-mxfp4-tp4-sglang.yaml`: boot healthy, oom clean, measured, ttr 905.5s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-ad2f3c8f53ff` item `item-4e0b93973e26` run `run-12a97c87715e` 2026-12-09 [arm] `recipes/explore/xing4.1-preview-285b-a17b-nvfp4-tp4-sglang.yaml`: boot dead, unmeasured, ttr 582.2s
- `rcpt-38432608a370` item `item-4e0b93973e26` run `run-b1a71fe3a3df` 2026-12-09 [arm] `recipes/explore/xing4.1-preview-285b-a17b-nvfp4-tp4-sglang.yaml`: boot dead, unmeasured, ttr 471s
- `rcpt-6995a7242b48` item `explore-kolibri-1.1-fp8` run `run-06e44a01db19` 2026-12-09 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot healthy, oom clean, measured, ttr 658.5s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-ba5f62616992` item `explore-kolibri-1.1-fp8` run `run-50caf485bf04` 2026-12-09 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot healthy, oom clean, measured, ttr 706.9s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-41a2e8038216` item `explore-kolibri-1.1-fp8` run `run-2877e41f1e8d` 2026-12-09 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot healthy, oom clean, measured, ttr 855.6s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-5376cec9c6de` item `explore-kolibri-1.1-fp8` run `run-56c6b5f91fff` 2026-12-09 [arm] `recipes/explore/kolibri-1.1-fp8-vllm.yaml`: boot healthy, oom clean, measured, ttr 734.5s, prefill_rows_excluded 0, returncode 0, total_records_seen 20, max_tokens 4096
- `rcpt-5b83618eb926` item `item-33c8684672b4` run `run-144bc1cae0f1` 2026-12-13 [arm] `recipes/explore/zz-zz-llamacpp-cuda135-engine-bump-retest-baseline.yaml`: boot healthy, oom clean, measured, legs 2, rungs 4, max_tokens 4096

## Support items

- `rcpt-fb19c7b50977` item `item-31454fc1c061` run `run-cf14b3df5f21` 2026-12-08 [support] `recipes/explore/ling-3.2-air-tp4-sglang.yaml`: boot preflight_failed, unmeasured
- `rcpt-a171678ad506` item `item-31454fc1c061` run `run-e7d5ad292799` 2026-12-08 [support] `recipes/explore/ling-3.2-air-tp4-sglang.yaml`: boot preflight_failed, unmeasured
- `rcpt-43a9d7cdef64` item `item-31454fc1c061` run `run-5f500d945ab7` 2026-12-08 [support] `recipes/explore/ling-3.2-air-tp4-sglang.yaml`: boot preflight_failed, unmeasured
- `rcpt-8c9993cfce2a` item `item-31454fc1c061` run `run-227fd649d262` 2026-12-08 [support] `recipes/explore/ling-3.2-air-tp4-sglang.yaml`: boot preflight_failed, unmeasured
- `rcpt-409a7c85e223` item `item-31454fc1c061` run `run-65a0324c88ec` 2026-12-08 [support] `recipes/explore/ling-3.2-air-tp4-sglang.yaml`: boot preflight_failed, unmeasured
- `rcpt-6b1458d826ed` item `item-31454fc1c061` run `run-a5d214d102c4` 2026-12-08 [support] `recipes/explore/ling-3.2-air-tp4-sglang.yaml`: boot preflight_failed, unmeasured
- `rcpt-88ae7f8f6c80` item `item-merge-fix-pr-369` run `-` 2026-12-12 [support] `item-merge-fix-pr-369`: boot no_repository_change, unmeasured
- `rcpt-eace622ac246` item `item-merge-fix-pr-353` run `-` 2026-12-13 [support] `item-merge-fix-pr-353`: boot no_repository_change, unmeasured
- `rcpt-f716fc94c13e` item `item-merge-fix-pr-426` run `-` 2026-12-13 [support] `item-merge-fix-pr-426`: boot no_repository_change, unmeasured
