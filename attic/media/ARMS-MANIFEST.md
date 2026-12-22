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

## Operator drain for retired zz probes (2026-12-22)

- `recipes/media/zz-qwen-image-2.1-turbo-4step-diffusers-script.yaml` — probe of the shipped Qwen-Image arm's native `sigmas` path (same image and checkpoint as `qwen-image-2.1-turbo-7b-bf16-diffusers-script.yaml`; 4-step cell **6.365 s** on the launcher's native schedule, receipt `head:~/benchmarks/vllm-032-20261022/qwen-image/`). Retired 2026-12-22 as a duplicate/no-longer-relevant probe once the native path became the launcher's sole schedule; model `Qwen/Qwen-Image-2.1-Turbo` stays cited by the shipped arm.

## Operator drain: MiniMax-H3 T2VA probe retired (2026-12-22)

| file | runtime | what it is | measured cell | receipt |
|---|---|---|---|---|
| `zz-minimax-h3-fl2va-t2va-sglang.yaml` | SGLang v1.0.0-cu130 (`lmsysorg/sglang:v1.0.0-cu130`) | MiniMax-H3 joint video+stereo-audio diffusion, single-rank TP=1 (AdaLN-pruned FP8 DiT 19.52 GiB + NVFP4-AWQ Qwen3-VL-32B text encoder 14.61 GiB + fp16 video VAE + fp32 audio VAE; 39.54 GiB components) | **No valid measured cell.** The 2026-12-02 manual boot is an **uninstrumented single-request probe, not a serving benchmark**: one 1344x768/4 s/4-step t2va clip in 200 s, TTR 675 s, 46.6 GiB peak, one seed, no cold/warm passes; **no quality instrument exists**. The only factory receipt `rcpt-0ea66c6082d1` (item `item-00317e6a65e0`, node-30) is `preflight_failed`, `measured=0`: BeeGFS snapshot preflight failed because node-30's snapshot directory was absent, so the serve never launched — an environmental/cache failure, not a negative serving verdict. | `head:~/benchmarks/minimax-rewrite-20261202/`; factory `rcpt-0ea66c6082d1` |

**Licence.** MiniMax H3 Community License — territorial: the Applicable Territory is worldwide minus EU/UK/KR/US, so a boot is permitted at a non-US site and not at a US site. Retired 2026-12-22 because no valid measured cell or quality instrument exists and the territorial condition bars a US-site boot; the in-file banner carries the settled authoring ruling (`TODO.md` #89) and the non-US deployment condition.

*Archived 2026-12-22 by the operator drain.*
