# Receipt: glm53-exl3-20261013

- **Source:** `.30` — `/home/red/benchmarks/glm53-exl3-20261013/`
- **Date:** 2026-10-13
- **Size:** 4 files, 13,861 B (28.7 KB on disk)
- **Cited by:** `attic/glm/AGENTS.md`; `attic/DONE.md`

GLM-5.3-Flash EXL3 3.0bpw on TensorFold TP=4 (ranks on `.30`–`.33`), script
launcher `tfrun-sglang.sh` + `tp4_start.sh` (`RESULT.md`).

- Engine `bertholomus/TensorFold@ddfad35` (glm-dsa-tp4), base
  `lmsysorg/sglang:dev-cu13`; `TF_GLM_KV=q5`, `TF_GLM_EMBED_SPLIT=1`,
  `TF_GLM_MTP_REUSE=2`, `--mtp-drafts 3 --parallel 4`; window 32,768, native
  1,048,576; startup estimate 88.58 GiB within 103.22 GiB; warm-up captured 50
  graphs in 122.6 s.
- Healthy: `/v1/models` → `GLM-5.3-EXL3-3.0bpw`, chat `27*43` → `1161`.
- C1 decode: **35.67 ± 3.13 t/s @ d0** and **35.89 ± 2.10 @ d8192** (decode
  phase, n=5).
- MTP acceptance: `mtp_accepted_total 1556 / mtp_drafted_total 2453` ≈ 63.4 %.

**Verdict:** TP=4 boot-verified runbook arm (unreleased engine fork; not a
shipped recipe).
