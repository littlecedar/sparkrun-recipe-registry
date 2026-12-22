# `attic/media/` — archived media-lane arms (provenance)

Nothing here is served by the registry; `recipes/media/` keeps the lane's shipped TTS, image and
video arms and indexes them from its own `README.md`. This directory holds retired probe arms that
already have a recorded verdict, kept tracked so the measurement is never lost and the restore is
one `git mv` away.

**Policy.** An arm lands here when its question is answered — measured cell or quoted refusal — and
the lane README row keeps the measured numbers (or this manifest carries them). Recipes here are
**frozen provenance**: do not retune them and do not clear a `sparkrun recipe validate` warning by
editing them, because `attic/` is outside the registry gate. To restore, `git mv` the file back to
`recipes/media/` and delete its row here.

## Manifest

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `zz-minimax-h3-fl2va-t2va-tp4-sglang.yaml` | SGLang v0.5.22 (`lmsysorg/sglang:v0.5.22-cu130`) | MiniMax-H3 four-rank video cell (QUESTIONS #7, TP=4 over `.31`–`.34`): AdaLN-pruned FP8 DiT 19.52 GiB + NVFP4-AWQ Qwen3-VL-32B text encoder 14.61 GiB + fp16 video VAE + fp32 audio VAE, 13.94 GiB/node resident | **Measured negative, 2026-10-24:** the four-rank serve deadlocks in the first distributed video request — denoise exchange, all four GPUs 0 %, warmup frozen at `0/1`, zero errors. Walls 1–2 (auto-tuner device probe → `speed` mode; hub-shaped component overrides under offline mode → absolute pool paths) are fixed in-recipe; wall 3 is engine-side | `head:~/benchmarks/tp4-window-20261024/H3-TP4-CELL-RESULT.md` (boots 12/13/14/15) |

**Licence.** MiniMax H3 Community License — territorial: the Applicable Territory is worldwide minus
EU/UK/KR/US, so a boot is permitted at a non-US site and not at a US site. Read the in-file banner
before any restore.

*Archived 2026-11-19 by the TP≥4 probe retirement pass.*

## Ranked retirement for the Unlimited-SVG NVFP4 arm (2026-12-17)

Ranked list `tools/retire-select.py --json --now 2026-12-17T13:42:24Z --base 539fa2a0`
(base `539fa2a0ba5427cafbc0eb05687dc7db57c2752f`), retired as the paired conservation
retirement for the Unlimited-SVG NVFP4 arm added in PR #532. It is the top-ranked `media`
arm on that list.

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `zz-pyannote-community-1-diarization-cpu.yaml` | CPU only (pyannote.audio + torch on `python:3.12-slim`) | CPU speaker-diarization instrument (`pyannote/speaker-diarization-community-1`) behind the lane HTTP server mod | **TTR 9.56 s**, RTF **0.247** (two-voice dialogue) / 0.62 (30 s synthetic), **DER = JER 2.83 %** on `tier-b-two-voice.wav`; one speaker on synthetic tonal files (DER 50.0 / 69.9 %) | `.35:~/benchmarks-pyannote/` |

*Archived 2026-12-17 under the recipe-conservation gate.*

## Ranked retirement for the Muse-Glimmer Flare arm (2026-12-22)

Ranked list `tools/retire-select.py --json --now 2026-12-22T22:58:24Z --base fa39dfb1`
(base `fa39dfb160cea441617c8f0b090b6cda4c0b7f39`, list digest
`2884d1830a2dee923c1271df02c5e1edc2b6ec76232d3b5b5d093d6cfc0d8d6b`), retired as
the paired conservation retirement for the new Muse-Glimmer 1.5 30B NVFP4 TP=1 arm.
It is the top-ranked arm overall on that list: **#1** · score **51.9** · evidence
`2026-12-11T16:17:19.822845Z` · verdict **failed** (`measured=False`, autofactory
receipt `item-00317e6a65e0/run-306bfadf2d07`) · model GB `0.0` · family MiniMax-H3.

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `zz-minimax-h3-fl2va-t2va-sglang.yaml` | SGLang 1.0.0-cu130 (`lmsysorg/sglang:v1.0.0-cu130`) | MiniMax-H3 single-node t2va/fl2va video+audio arm (territorial licence, non-US deployment only): AdaLN-pruned FP8 DiT + NVFP4-AWQ Qwen3-VL-32B text encoder + fp16 visual / fp32 audio VAE | booted 2026-12-02: TTR 675 s (warmup incl.), one t2va clip (1344×768, 4.46 s, 4 steps) in **200 s** at **46.6 GiB peak** | `head:~/benchmarks/minimax-rewrite-20261202/` |

*Archived 2026-12-22 under the recipe-conservation gate.*

## Operator drain for retired zz probes (2026-12-22)

- `recipes/media/zz-qwen-image-2.1-turbo-4step-diffusers-script.yaml` — probe of the shipped Qwen-Image arm's native `sigmas` path (same image and checkpoint as `qwen-image-2.1-turbo-7b-bf16-diffusers-script.yaml`; 4-step cell **6.365 s** on the launcher's native schedule, receipt `head:~/benchmarks/vllm-032-20261022/qwen-image/`). Retired 2026-12-22 as a duplicate/no-longer-relevant probe once the native path became the launcher's sole schedule; model `Qwen/Qwen-Image-2.1-Turbo` stays cited by the shipped arm.
