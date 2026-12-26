# Receipt: glm53-exl3-tp2-trial-20261013

- **Sources:** `.30` — `/home/red/benchmarks/glm53-exl3-tp2-trial-20261013/`
  (21 files, 134,729 B) and `.34` —
  `/home/red/benchmarks/glm53-exl3-tp2-trial-20261013/` (17 files, 128,354 B);
  the 17 shared files are byte-identical, `.30` adds `bench-c1.sh`,
  `chat-roundtrip.json`, `clone-commit.txt`, `serve-rank1.log`.
- **Date:** 2026-10-13
- **Size:** 192.5 KB (.30) / 180.2 KB (.34) on disk
- **Cited by:** `attic/glm/AGENTS.md`; `attic/DONE.md`

GLM-5.3-Flash EXL3 4bpw on TensorFold TP=2 (`.34`+`.35`, port 8888), upstream
checkout `3fd60dfc836f…` (`clone-commit.txt`).

- Two boots at the 1M window: KV pool **1,875,968** and **2,289,664 tokens**
  (`start.log` / `start2.log`); `--parallel 4`, fp8 KV, DFlash2 drafts.
- C1: **58.51 ± 4.53 t/s @ d0**, 54.11 ± 3.44 mid, **60.46 ± 3.77 @ d8192**.
- DFlash2 acceptance over the quality run: **1,586 / 2,032 = 78.1 %**.
- Quality battery (`max_tokens: 4096`): **37/37** (easy 19/19, hard 18/18);
  needle 1M ladder PASS at depths 10 and 50 (99,936 / 99,974 prompt tokens).
- Round-trip and tool-call checks pass (`chat-roundtrip.json`, `toolcheck.log`).

**Verdict:** TP=2 boot-verified; recorded in `recipes/glm/README.md`.
