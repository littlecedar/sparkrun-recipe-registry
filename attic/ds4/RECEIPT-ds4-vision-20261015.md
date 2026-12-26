# Receipt: ds4-vision-20261015

- **Source:** `.30` — `/home/red/benchmarks/ds4-vision-20261015/`
- **Date:** 2026-10-15
- **Size:** 15 files, 17,208 B (45.1 KB on disk)
- **Cited by:** `attic/ds4/AGENTS.md`; `attic/DONE.md`

TP=2 boot and vision probe of the `--vision` overlayed combined DeepSeek-V4.1
recipe on `.34`/`.35` (task `8ef9b6c9a550c389_3510a5e0d37d`).

- Image identical on both nodes (`littlecedar/dgx-spark-dsv41@sha256:fabbe861…`);
  launched 10:50:10, HTTP ready on `.34` at 10:51:33; container-start TTR HTTP
  58.075 s; served id `littlecedar/DeepSeek-V4.1-Flash-EXL3-2.9bpw-with-engram`,
  `max_model_len: 1048576`.
- Launcher logs `vision ON` (43 gates; engine flag `--vision`) and vision tower
  0.90 GiB on rank 0; engine ready with context 1,048,576, DSpark 5 drafts.
- Colour probes (`vision-check.py`): red/green/blue all **HTTP 400** — the chat
  template rejects the image special token inside message content.
- Text-only control returned HTTP 200 without naming a colour; `hits=0/3`,
  `control_named=False` → **FAIL**.
- Workload stopped cleanly; both nodes show zero containers afterwards and full
  memory available.

**Verdict:** text serves at TP=2 with Engram loaded and the vision path enabled,
but image input is still refused by the served chat template; vision shipping
stays gated.
