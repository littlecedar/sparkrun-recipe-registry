# Receipt: mellum-mtp-20261022

- **Sources:** `.30` — `/home/red/benchmarks/mellum-mtp-20261022/` (51 files,
  437,716 B; `REPORT.md`, A/B logs, variant YAMLs, control ladder);
  `.34` — `/home/red/benchmarks/mellum-mtp-20261022/` (12 files, 191,746 B;
  `REPORT.md`, build/probe/push logs); `.32` —
  `/home/red/benchmarks/mellum-mtp-20261022/` (2 files, 17,747 B; canceled
  `build-cu131` log).
- **Date:** 2026-10-22
- **Size:** 561.2 KB (.30), 245.8 KB (.34), 28.7 KB (.32) on disk
- **Cited by:** `attic/explore/AGENTS.md`

Stock-upstream llama.cpp build (LLAMA_REF `9df0b73c7`, native arm64 on `.34`)
and Mellum MTP A/B.

- Builds passed gates and produced `littlecedar/dgx-spark-llama-cpp:upstream-9df0b73-cu130`
  (`sha256:31181fd3…`, 154.93 s) and the arch-121 probe tag (151.19 s); flint
  build 505.56 s; `.32`'s `Dockerfile.cu131` build was canceled.
- Same-node A/B: scitrera `b10549-cu131` (llama.cpp `b2e5e9b`) decodes at
  **120.0/122.1 t/s**, the new engine only **8.3–8.7 t/s** (≈14× regression,
  GPU ~46 % util / CPU ~470 %) — not a launch flag issue.
- MTP head loads and works: accept rates **77.5 % / 69.3 %** (mean len 1.77 /
  1.69), 12.5 / 12.1 t/s on the crippled engine (+44 %); the pre-registered
  C1 > 114 t/s falsifier is not measurable.
- Control ladder on the new engine: d0 c1/c2/c5/c10 8.32 / 16.22 / 36.06 /
  24.38 t/s.

**Verdict:** do not replace the scitrera pin (14× slower); MTP stays blocked on
an engine that decodes this model at the old speed; recipe unchanged.
