# Media lane

Generation and tooling models on one DGX Spark: speech synthesis, speaker diarization, image and
video generation, and a text rewriter. This lane was split out of Explore on **2026-10-22** (owner
directive): Explore keeps the language and agentic arms, and every arm whose product is not text —
or whose job is to transform text rather than answer — lives here. Everything in this lane is
1 node, and the CPU serves cost no GPU.

The lane's recipe count is derived by `tools/doc-census.py` rather than restated here; the arms
group as measured arms (drama TTS, Kokoro TTS, phonon TTS, Inworld voice isolation, Qwen-Image on
both routes, LTX-2.5, humanizer Q6_K, Kromoss image, and the Unlimited-SVG BF16 image-to-SVG control),
the archived pyannote diarizer and the retired MiniMax-H3 T2VA, MiniMax-H3 TP4 and Qwen-Image 4-step probes, and authored-not-booted arms — eval-only
(`idol-1.8b-bf16-3dgs-script`, image to 3D Gaussian splats, 2026-11-08 — see its prerequisites; and
`viggle-remake-h3-lora-v2v-comfyui-script`, MiniMax-H3 video remake through ComfyUI, 2026-11-16),
license-clean (`moss-image-sft-5b-bf16-diffusers-script`, the vendor MOSS-Image pair's serving
half, and `audio8-realistic-air-0.6b-bf16-transformers-tts`, a 0.6B DualAR TTS — both 2026-11-22),
and the Unlimited-SVG NVFP4 sibling (2026-12-16).
Design and bring-up
history lives in [`attic/explore/`](../../attic/explore/), written while these arms were in that
lane; the recipe YAML keeps only the crucial operational notes.

**The two `vllm-omni` arms moved once and now hold.** `vllm/vllm-omni` publishes nightly tags and no
stable release that carries the patches this lane needs yet, so both arms pin
`nightly-<commit>@sha256:<digest>`. The owner's 2026-11-06 answer ended the perpetual chase: both
arms forward-moved to `nightly-0c5dab18…` and were booted 2026-11-07 (§Repin boot results), and
they stay there (`TODO.md` §Settled questions `#65`) — the next move is to a **stable** artifact if
one ever appears carrying the patches, never to the following nightly. A tag upstream deletes while
its digest still serves is reported **`container-tag-retired`** by `tools/refresh-sweep.py` — drift
to re-pin, never a broken pin, and never `current` — so rotation still surfaces on its own with no
cron entry, and any re-pin stays boot-gated.

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [Selection (2026-10-22)](#selection-2026-10-22)
- [Repin boot results (2026-11-07)](#repin-boot-results-2026-11-07)
- [whistle ASR probe (no recipe yet)](#whistle-asr-probe-no-recipe-yet)
- [phonon-31m TTS probe (no recipe yet)](#phonon-31m-tts-probe-no-recipe-yet)
- [drama-3-35b-a3b-fp8-vllm-omni-tts](#drama-3-35b-a3b-fp8-vllm-omni-tts)
- [kokoro-82m-tts-cpu](#kokoro-82m-tts-cpu)
- [qwen-image-2.1-turbo-7b-bf16-diffusers-script](#qwen-image-21-turbo-7b-bf16-diffusers-script)
- [qwen-image-2.1-turbo-7b-bf16-vllm-omni](#qwen-image-21-turbo-7b-bf16-vllm-omni)
- [kromoss-mossimage-5b-bf16-diffusers-script](#kromoss-mossimage-5b-bf16-diffusers-script)
- [moss-image-sft-5b-bf16-diffusers-script](#moss-image-sft-5b-bf16-diffusers-script)
- [audio8-realistic-air-0.6b-bf16-transformers-tts](#audio8-realistic-air-06b-bf16-transformers-tts)
- [idol-1.8b-bf16-3dgs-script](#idol-18b-bf16-3dgs-script)
- [viggle-remake-h3-lora-v2v-comfyui-script](#viggle-remake-h3-lora-v2v-comfyui-script)
- [ltx-2.5-22b-nvfp4-t2v-comfyui-script](#ltx-25-22b-nvfp4-t2v-comfyui-script)
- [LTX-2.5 measured cells (runbook)](#ltx-25-measured-cells-runbook)
- [humanizer-12b-q6k-llamacpp](#humanizer-12b-q6k-llamacpp)
- [zz-pyannote-community-1-diarization-cpu](#zz-pyannote-community-1-diarization-cpu)
- [inworld-voice-isolator-gpu-script](#inworld-voice-isolator-gpu-script)
- [phonon-31m-tts-cpu](#phonon-31m-tts-cpu)
- [unlimited-svg-3.3b-mxfp4-image-to-svg-vllm](#unlimited-svg-33b-mxfp4-image-to-svg-vllm)
- [unlimited-svg-3.3b-bf16-image-to-svg-vllm (BF16 quality control)](#unlimited-svg-33b-bf16-image-to-svg-vllm-bf16-quality-control)
- [unlimited-svg-3.3b-nvfp4-image-to-svg-vllm](#unlimited-svg-33b-nvfp4-image-to-svg-vllm)
- [Mods](#mods)
- [Declined updates](#declined-updates)
- [Attic index](#attic-index)
- [Lane notes](#lane-notes)

## Repin boot results (2026-11-07)

Both `vllm-omni` arms took the one forward move the owner authorized, serialized on `.30`, each pulled by
digest and re-tagged `nightly-0c5dab18-repin`:
`vllm/vllm-omni:nightly-0c5dab181d46a455a379e7fbf05182ab45ad1825` index
`sha256:84f7a372f56d984cbde1dc4a886920113f4734703ce0071d3556eb0bbd9e00c7`, arm64 child
`sha256:6159e986…`.

| arm | boot result |
|---|---|
| `drama-3-35b-a3b-fp8-vllm-omni-tts` | `fish_omni` loads through the two-stage `AsyncOmni`; WAV 372,780 B RIFF/WAVE 44.1 kHz mono 16-bit, 4.226 s, peak 0.899 FS, RMS 0.1985; PCM TTFA **0.661 s**, **RTF 0.637** |
| `qwen-image-2.1-turbo-7b-bf16-vllm-omni` | `QwenImage21Pipeline` with the 32-block regional compile; PNG 4,196,804 B with PNG magic; first request **13.655 s** wall (stage_gen 13,548 ms, denoise 1,693.5 ms, 1,048,576 px) |

**Caveats, so these boots are read for what they are:**
- **qwen-image's first request is +24 % over the recorded band and is not that band.** 13.655 s against
  the 10.995 / 11.084 s first requests this arm recorded on the older digest (`dev29`; the new build
  reads `dev311`). One sample, and the **warm band was not re-measured** — the shipped 8.610–8.704 s
  cells stand on the old pin until a warm ladder runs on this one. 13.655 s is not a rate.
- **drama-3's 0.637 RTF is a different render**, not a re-measurement: 4.226 s of audio from an unseeded
  prompt, against the shipped 0.848 ± 0.015 band at ~4.6 s and 0.813 at 28.7 s.

**drama-3's weights moved too, and that boot answered yes.** The same operator round checked the upstream
checkpoint ahead of the pin: `-o model_revision=78e5ab79e49aa9a25abe8799eff2c4d73a1c3216` reached the
serve line with no override warning, the engine resolved `snapshots/78e5ab79…` (25 files, 41.50 GB:
15 safetensors shards + `codec.pth` 1.87 GB), `fish_omni` loaded, and a seeded WAV came back RIFF/WAVE
44.1 kHz mono 16-bit, 4.737 s, peak 0.849 FS, RMS 0.1476, TTFA **0.650 s**, RTF **0.634** — no
regression against the old-weights render (RTF 0.637, TTFA 0.661 s), and TTR fell 541 s → 490 s. The
revision is a re-shard, not a re-export: `config.json` carries the same content (the only byte difference
is a dropped trailing newline). **The committed pin is the durable half:** `-o model_revision=` moves the
engine only, while sparkrun's staging stays on the recipe's own `model_revision`, so a cold host or a
cache prune would have served the old SHA — hence the top-level pin in the recipe, moved in the same
commit as the image.
- **The `metrics bridge: matched …` line is absent here because nothing scraped `/metrics`.** The wrapper
  is fail-open by design and prints only series a scrape returned, so absence says "no scrape", not "no
  bridge". The bridge's own open cell is unchanged: one scrape decides the line.

**Two operator traps this repin hit, both launch-side:**
- **`-o container=<ref>` is ignored by the `vllm-distributed` runtime.** The image has to be overridden
  with the top-level `--image <ref>`; the `-o` key sits unread while the launch runs the recipe's own pin.
- **A launch without `--cluster WOPR` dies** with `prepared model is not visible through the workload
  mounts` — the model path is mounted by the cluster config, so a bare `-H <node>` boot of these arms is
  a guaranteed dead boot, not a slow one.

## Selection (2026-10-22)

This lane is organized by **task**, not by a single scored axis: a TTS arm is judged on real-time
factor and wav integrity, an image arm on seconds per image and peak memory, a rewriter on fact
fidelity. None of them is a chat arm, so the house decode ladder does not apply — the `—` cells
below are by design, not missing measurements.

| arm | C1 / task rate | size · memory | tested surface | receipt |
|---|---|---|---|---|
| `drama-3-35b-a3b-fp8-vllm-omni-tts` | **RTF 0.848 ± 0.015** at 4.6 s audio; **0.813** at 28.7 s; streaming TTFA **0.646 s** | 36.88 GiB checkpoint · **37.69 GiB loaded** · TTR 437.0 s cold / 417.0 s warm | WAV integrity (44.1 kHz mono 16-bit, peak 0.48–0.95 FS), seeded byte-identical decodes; intelligibility now scored by the whistle instrument below (WER 0–1.2 % on this render set) | `~/benchmarks/drama-20261022/` |
| `kokoro-82m-tts-cpu` | **RTF 0.588–0.601** (1.66–1.70× realtime) | 0.305 GiB ONNX weights · **1.55 GiB process RSS** · HTTP-ready 14.4 s | wav round-trip + `/health`; 24 kHz mono 16-bit | `~/benchmarks/kokoro-tts-20261019/` |
| `qwen-image-2.1-turbo-7b-bf16-diffusers-script` | **0.088 img/s** (11.33–11.41 s @1024²; **53.24 s @2048²**) | 32.5 GB · peak 36.85/37.68 GiB @1024², **56.51/59.78 GiB @2048²** | single denoise lock, one request at a time | `~/benchmarks/qwen-image-20261014/`, `~/benchmarks/media-gen-20261018/REPORT.md` |
| `qwen-image-2.1-turbo-7b-bf16-vllm-omni` | **8.610–8.704 s warm** (11.0 s first request of a boot) @1024² 8-step; **10/10 PNGs byte-identical** | same checkpoint · engine peak **34.91 GiB** (`peak_memory_mb` 35,748) · TTR **251 s cold / 209 s warm** | seeded renders deterministic across boots; **two-ink prompt violated** (6 hue families); 4/8/12 steps byte-identical; stopped, node back to 0 containers | `~/benchmarks/omni-qwen-image-20261022/` |
| `kromoss-mossimage-5b-bf16-diffusers-script` | **143.884 s/img** control (50-step CFG-3); **18.341 s/img** with the 8-step dmd2 LoRA | ≈27.2 GiB resident (bf16 10.16 GB + TE 16.79 GB + VAE 0.25 GB) · peak alloc 28.19 GiB control / 26.44 GiB LoRA | seeded renders; **step knob proven live** (8- vs 12-step) | `head:~/benchmarks/tp4-lane-20261024/kromoss/` |
| `moss-image-sft-5b-bf16-diffusers-script` | **never booted** (authored 2026-11-22) | 27.23 GB of weights · ~30–36 GiB peak expected | none — the card's 50-step CFG-3 control, ~100 DiT forwards/image | — |
| `audio8-realistic-air-0.6b-bf16-transformers-tts` | **never booted** (authored 2026-11-22) | 2.39 GiB repo (1.20 GB bf16 weights + 1.35 GB codec) | none — no RTF, no wav round-trip, no WER | — |
| `ltx-2.5-22b-nvfp4-t2v-comfyui-script` | **78.1 s/clip warm** (100.13 s cold) @1344×768, 121 f, 24 fps | 36.9 GB · peak **83.45–84.00 GiB** | ffprobe (h264 + AAC) and a decoded frame | `~/benchmarks/ltx25-recipe-20261021/` |
| `humanizer-12b-q6k-llamacpp` | **C1 17.92 ± 0.04 t/s** @ d0 (`/v1/completions`) | 10.03 GB · TTR 10.8 s | 40-rewrite fact-fidelity instrument: **0 genuine fact errors** (bf16 baseline 1) | `~/benchmarks/humanizer-20261022-q6k/` |
| `zz-minimax-h3-fl2va-t2va-sglang` | **retired 2026-12-22** — the 2026-12-02 manual boot is one uninstrumented single-request probe (TTR 675 s; one 1344x768/4 s/4-step t2va clip in 200 s), **not a serving benchmark**; factory receipt `rcpt-0ea66c6082d1` was `preflight_failed` (BeeGFS snapshot absent on node-30; serve never launched) | 40.1 GB components · **46.6 GiB peak** (manual probe only) | strict delivery checked once (h264/yuv420p 24 fps + 32 kHz stereo AAC, A/V 4.458/4.450 s); **no quality instrument exists**; non-US deployment only | `head:~/benchmarks/minimax-rewrite-20261202/` |
| `zz-minimax-h3-fl2va-t2va-tp4-sglang` | **measured negative 2026-10-24** — four-rank serve deadlocks in the first video request (denoise exchange; see the arm section) | 13.94 GiB/node resident at TP=4 | walls 1–2 fixed in-recipe; wall 3 is engine-side | `head:~/benchmarks/tp4-window-20261024/H3-TP4-CELL-RESULT.md` |
| `zz-qwen-image-…-4step-diffusers-script` | 4-step request **6.365 s** on the launcher's native `sigmas` path | same peak as the shipped arm | retired 2026-12-22 (duplicate probe, archived in `attic/media/`) | `head:~/benchmarks/vllm-032-20261022/qwen-image/` |
| `zz-pyannote-community-1-diarization-cpu` | **TTR 9.56 s**, RTF **0.247** (real two-voice dialogue) / 0.62 (30 s synthetic) on 5 cores, no GPU | 8.1M params, 33.7 MB repo, CPU only | **DER = JER 2.83 %** on `tier-b-two-voice.wav` (real speech, correct 2-speaker count, deterministic); **one speaker** on 2- and 3-voice synthetic tonal files (DER 50.0 / 69.9 %) | `.35:~/benchmarks-pyannote/` |
| `whistle-asr-cpu` (probe, no recipe yet) | **WER 0.000** on c1/c2/c3/t0/para renders, **0.0118** on the 85-word long render (1 sub: "Rita"→"Reader"); transcripts **byte-identical 11/11** across runs; silence/−60 dBFS noise hard-rejected (exit 1, no hallucination) | 16.9 MB `whistle.cact` + 1.4 MB vendor `linux-arm64` needle binary, CPU only | vendor binary runs unmodified on GB10 aarch64; depth A/B (depth 2 = 2.6× faster, costs accuracy) | `~/benchmarks/tp4-lane-20261024/whistle/` |
| `phonon-31m-tts-cpu` (probe, no recipe yet) | **RTF ~0.17** (4.56 s audio / 0.755 s wall, q8, CPU); **WER 0.000** through the whistle instrument on all four renders | 64.5 MB q8 gguf + tokenizer, ~1 ptts wheel install | `ptts` aarch64 wheel exists (0.4.1, no source fallback); **not byte-deterministic per invocation** (same seed/text/threads differs in PCM) | `~/benchmarks/tp4-lane-20261024/phonon/` |
| `inworld-voice-isolator-gpu-script` | **RTF 0.2314** (1 s fixture, 0.255 s wall) | 489 MB checkpoint · 0.49 GB | `POST /v1/audio/isolate` on the tracked fixture: HTTP 200, 192,080 B 48 kHz mono float32 WAV, `/health` offline/cuda; **quality unscored** — no isolation-quality instrument or clean reference; 10 s-clip falsifier not separately measured | `head:~/benchmarks/campaign-20261122/inworld-voice-isolator-first-boot/run.md`; PIN-CVE-C PASS `head:~/benchmarks/media-boot-20261202/` |

**What is not here.** indra-ocr remains a research-only entry in `mad-science/TODO.md`
(no recipe, no download, no boot). GigaChat3.5-Omni-432B-A28B (2026-12-01 checkpoint census,
media lane call) is **no-fit on a quartet** and has no recipe: 433,568,418,560 params (430.28B
FP8_E4M3 + BF16 encoders), 40 layers, hidden 7,168, 256 experts top-8, MLA + GatedDeltaNet, three
MTP heads, 131,072 context, InternViT 300M vision + GigaAM audio encoders, repo 436,987,523,943 B,
MIT; engine support rides on SGLang PR #51276 (open at `73fe0577`), vLLM has no `gigachat3_5_omni`,
and the card's reference launch is TP8 on eight H100s — 406.98 GiB of weights over TP4 is 101.7 GiB
per node against ~110–118 GiB usable, leaving 8–16 GiB before KV/activations/encoders; it would
need eight nodes. MOSS-Image ships twice: `kromoss-mossimage-5b-bf16-diffusers-script`
is the `lodestones` fine-tune, and `moss-image-sft-5b-bf16-diffusers-script` is the vendor pair's
serving half; Timestral, the time-series forecaster, ships in the
[decision lane](../decision/README.md#timestral-209m-forecast-cpu).
A recipe appears in this lane only once it is authored.

## whistle ASR probe (no recipe yet)

`Cactus-Compute/whistle` · **16.9 MB single-file ASR** · **probed 2026-10-24 (`.34`, CPU-only one-shot containers)**.

- **What it is:** the lane's missing WER instrument — the pyannote diarizer answers speaker structure,
  whistle answers word fidelity. Vendor `needle3` `linux-arm64` binary (sha256 `a7dd07f7…`) +
  `whistle.cact` (sha256 `b6e02f04…`), Apache-2.0, ungated; runs unmodified on the GB10 aarch64 host
  inside `python:3.12-slim@sha256:5b5fe805d367…` (the archived pyannote recipe's pinned base). No build, no GPU.
- **Measured** (`~/benchmarks/tp4-lane-20261024/whistle/`, `REPORT.md`): WER 0.000 on c1-plain/-r3/-r4/-r5,
  c2-clone, t0-r1, c3-tags (`[sighs]`/`[laughs]` neither rendered nor transcribed) and para-r1
  ("ten percent" → "10 %" normalizes equal under the card's Whisper-normalizer convention);
  **0.0118 on the 85-word long render** ("Rita" → "Reader", one sub). c1-plain-r2 scores 0.46 only
  because that take is the known 2.368 s under-render — needle transcribed exactly the words present.
  **Transcripts byte-identical 11/11** across independent runs. Digital silence and −60 dBFS noise are
  hard-rejected (exit 1, `cannot read … (RIFF WAV)`) — no hallucination path. `--audio-depth` ladder:
  depth 2 is ~2.6× faster on 28 s audio (1,419 vs 550 tok/s) and costs accuracy; full depth is the
  instrument default. `needle whistle compare` is absent from this build's flag surface.
- **Unblocks:** the phonon-31m item's full TTS-intelligibility cell (render → transcribe → WER).
  A `whistle` serve recipe is a candidate once the instrument chain is exercised end-to-end.

## phonon-31m TTS probe (no recipe yet)

`gradium/phonon-31m-en` · **31M-param English TTS, 64.5 MB q8** · **probed 2026-10-24 (`.34`, CPU-only one-shot containers)**.

- **Install:** `pip install ptts` on aarch64 resolves `ptts-0.4.1` from a manylinux-aarch64 wheel —
  the item's documented transformers-from-source fallback is not needed. Model staged as a local
  snapshot (`-m <dir>`), so the Hub is never contacted at render time.
- **Render:** fixed default voice, drama-3 c1 text: 4.56 s of 24 kHz mono audio in 0.755 s wall
  (**RTF ~0.17**, ~6× realtime).
- **Determinism caveat:** ptts 0.4.1 is **not byte-reproducible across invocations** — same text,
  seed and temperature produce identical-length but different PCM (persists with `-t 0` and
  `--threads 1`). Score phonon A/Bs at the transcript/metric level, never byte level.
- **Intelligibility (the lane's first full cell):** whistle transcribes all four renders at
  **WER 0.000** against the c1 ground truth (`~/benchmarks/tp4-lane-20261024/phonon/REPORT.md`).
  The kokoro-vs-phonon hard-sentence A/B is closed below.

### The kokoro-vs-phonon hard-sentence WER A/B (2026-10-25, `.35`)

The card's hard set is unpublished, so the A/B renders an authored 12-sentence structured-data set
(numbers, dates, codes, units; `.scratch/tplt4/hard-sentences.tsv`) plus the c1 control, twice per
arm — kokoro through the shipped recipe's `kokoro-fastapi-cpu` image (`af_heart`), phonon through
`ptts` q8 seed 1234 — and transcribes every wav twice with whistle at full depth (104 rows, rc 0
across the board). Scoring is **literal WER** (whisper-normalizer + difflib, no LLM-assisted
equivalence), so the numbers sit far above the card's published 1.5 %/3.5 % and are comparable only
to each other:

| arm | renders | literal WER | typical misses |
|---|---|---:|---|
| **phonon-31m q8** | 26 (2 takes × 13 sentences) | **0.1747** | calibration words ("mL" → "millilitres"), "shipped" → "ship" |
| **kokoro-82m** | 26 (2 takes × 13 sentences) | **0.2329** | flight codes ("BA 287" → "B.A. 200, and 87"), serials ("SN-00-7X-4412" → "SN0 to 7x4412"), "gate T-9" → "189" |

**Verdict: phonon wins the hard-sentence cell** (over 584 scored reference-word instances),
direction agreeing with the card's claim that kokoro is weakest on structured text. Instrument
question decided: **whistle + transcript-level scoring is the lane's hard-sentence instrument**;
whistle transcripts were byte-identical across independent container runs (52/52), while phonon's
same-seed take pairs differ in PCM (13/13) — confirming both instruments' known determinism
properties. Operational trap for any ptts caller: pass the model **directory** to `-m` (`ptts -m
/m …`); a bare `.gguf` path fails, and mounting a symlinked HF snapshot dir breaks the checkpoint
check — copy the snapshot files first. Receipts: `~/benchmarks/tplt4-20261024/ab/`.


## [drama-3-35b-a3b-fp8-vllm-omni-tts](drama-3-35b-a3b-fp8-vllm-omni-tts.yaml)

vLLM-Omni · **1 node (TP=1)** · **booted 2026-10-22 (`.34`), two boots**.

- **Pool era (2026-10-26): the weight body is NOT pool-resident — re-fetch required before any boot.**
  A window-4 boot on `.30` (task `sparkrun_c8829c3570d86002_1378d9c98cd5`) died with
  `LocalEntryNotFoundError: Cannot find an appropriate cached snapshot folder` despite a correct
  in-container env (`HF_HUB_CACHE=/cache/huggingface/hub`) and a visible snapshot dir: the pool's
  `models--fishaudio--drama-3` is a stub (snapshot `b2b5ee99…` holds `config.json` only, blobs
  empty, no refs) — on `.30`, every quartet node and the pool alike (5,535 B total), the 2026-10-24
  migration dedup having dropped the 68 GB body everywhere, including the `.34` node-local copy the
  2026-10-22 measurement used. Same failure class as the Mellum2.1 main GGUF. Diagnosis cost one
  container; the engine's own error is accurate, and a boot against a stubbed repo fails in seconds.
  Re-fetch owned by tp4-recovery (detached, done-marker under `~/benchmarks/tp4-single-20261026/`).

> **LICENSE — revenue-gated.** `fishaudio/drama-3` is under the **FISH AUDIO COMMUNITY LICENSE
> AGREEMENT v1.0**: non-commercial and research use only, and commercial use only below a USD
> 500,000 annual-revenue threshold. Read `LICENSE.md` in the checkpoint before serving this to
> anyone. Weights stay in the HF cache, never in the image.

- **Model:** `fishaudio/drama-3` (weights pinned `78e5ab79…`, moved 2026-11-07 from `b2b5ee99…` —
  §Repin boot results) — 35B total / 3B active TTS with a 10-codebook audio decoder, served by
  `vllm-omni serve --omni` on one DGX Spark.
- **Engine / knobs:** `vllm/vllm-omni:nightly-0c5dab18…@sha256:84f7a372…` digest-pinned, forward-moved
  2026-11-07 from `nightly-15bce345…` and booted on the new digest (§Repin boot results; the RTF band
  below is from the older one); two-stage omni pipeline (AR backbone + DAC codec stage), util split
  `0.55` / `0.06`. `--stage-init-timeout 1800` ships because
  the engine's 300 s default is a deadline for the load+compile budget, not a load time.
- **Boot trap, worth keeping:** the first boot loaded the model in 242.84 s and was killed 2 s after
  `torch.compile` finished, because cold load + compile was ~298 s against the 300 s default. A port
  answer is not readiness either — a foreign listener once satisfied a port probe; gate on
  `/v1/models` naming `fishaudio/drama-3`.
- **Measured:** warm RTF **0.848 ± 0.015** at ~4.6 s of audio and **0.813** at 28.7 s, streaming PCM
  TTFA **0.646 s**, 44.1 kHz mono 16-bit out; TTR **437.0 s cold / 417.0 s warm** (compile cache).
  **Pass a `seed`**: seeded takes are byte-identical (10/10) and length scales with input
  (0.357 s/word at 13 words, 0.327 at 44); unseeded, one 13-word sentence returns 4.2–7.7 s of audio
  (σ 0.93, n=10). `temperature` is not a request field on this API.
- **Open cell:** intelligibility is unmeasured — no ASR model on the node; the owner's ears on four
  named wavs decide it (the archived `attic/media/zz-pyannote-community-1-diarization-cpu.yaml` covers who-spoke-when only).
- **License:** FISH AUDIO COMMUNITY LICENSE AGREEMENT v1.0 (revenue-gated, see banner).
- **Details:** [`attic/explore/AGENTS.md`](../../attic/explore/AGENTS.md).

## [kokoro-82m-tts-cpu](kokoro-82m-tts-cpu.yaml)

Kokoro-FastAPI CPU image · **1 node, CPU only** · **boot-verified 2026-10-19 (`.34`)**.

| field | value |
|---|---|
| repo id | [`hexgrad/Kokoro-82M`](https://huggingface.co/hexgrad/Kokoro-82M) (pinned `f3ff3571` — checkpoint identity; the image serves its baked ONNX export) |
| accuracy | **not scorable** — no instrument in the registry has a TTS pass; the gate is a wav round-trip + real-time factor |
| size | 0.305 GiB of ONNX weights; **1.55 GiB container / 1.41 GiB server RSS** measured |
| API | `POST /v1/audio/speech` (OpenAI shape) + `GET /health`; **CPU** |
| TP | 1 |
| flags | 🤏 smol · 🖥 cpu · 👄 speech |
| status | **BOOT-VERIFIED 2026-10-19** (`.34`, container-start TTR HTTP-ready 14.4 s) |

An 82M StyleTTS2/ISTFTNet model served by Kokoro-FastAPI's CPU image
(`ghcr.io/remsky/kokoro-fastapi-cpu@sha256:f54c5960…`, the only published digest-pinned multi-arch
CPU image with kokoro-onnx, onnxruntime and espeak-ng and the model set baked at build). The image
bakes the voices and takes no model argument, so the recipe declares
`distribution_config.models.enabled: false` — otherwise the launch contract rejects a command that
never names the staged snapshot. It runs on the same `taskset -c 0-4,10-14` A725 set as the decision
CPU arms and costs no GPU. Pinned to a digest because the image's default `DOWNLOAD_MODEL=true`
would re-fetch weights on every boot; the recipe passes `DOWNLOAD_MODEL=false`.

Measured on the first boot (`~/benchmarks/kokoro-tts-20261019/`): RTF **0.588-0.601** over two text
lengths (77 and 1,062 chars, two measured repeats each after a warm-up), i.e. **1.66-1.70x
realtime**; `/health` 200 in 21 ms; the server process observed at 317 % CPU. The wav is 24 kHz mono
16-bit. **Client caveat:** the response is streamed and its `data` chunk size is `0xFFFFFFFF`, so
decode by byte length — a naive header read reports tens of thousands of seconds.

The memory line matters for any co-location budget: the quoted 0.305 GiB is the weights, while the
process carries Python, onnxruntime, espeak-ng and the voice tensors — `docker stats` read
**1.552 GiB**. The decision lane's co-location arithmetic counts this 1.55 GiB.

**License:** Apache-2.0. Receipt: `~/benchmarks/kokoro-tts-20261019/` (`REPORT.md`, `probe.json`,
four wavs).

## [qwen-image-2.1-turbo-7b-bf16-diffusers-script](qwen-image-2.1-turbo-7b-bf16-diffusers-script.yaml)

diffusers engine (no `sglang`/vLLM serves it) + [`recipes/media/mods/qwen-image-2.1-turbo-launcher`](mods/qwen-image-2.1-turbo-launcher) ·
**1 node** · eval-only · **kept 2026-10-19 — media-gen arm whose cells are closed**.

> **LICENSE — NON-COMMERCIAL ONLY.** `Qwen/Qwen-Image-2.1-Turbo` is under the **Qwen Research
> License Agreement** (card `license: other`, `license_name: qwen-research`): **FOR NON-COMMERCIAL
> PURPOSES ONLY**. This registry is distributed to third parties. A recipe ships a repo id, not
> weights — each downloader fetches from the Hub and accepts the license there — but **neither the
> weights nor images generated from them may be used commercially**. An operator needing commercial
> use must swap the checkpoint; the serving path
> (`recipes/media/mods/qwen-image-2.1-turbo-launcher` + this recipe) is checkpoint-agnostic. **Owner
> call 2026-10-14: ship the recipe with this banner.**

- **Model:** `Qwen/Qwen-Image-2.1-Turbo` (pinned `fc13ba1986`), text-to-image + editing, 8-step
  distilled at CFG=1.
- **Size / memory:** 32.5 GB bf16 (DiT 14.2 + text encoder 17.5 + VAE 0.68); peak ~36.85 GiB torch
  alloc / 37.68 GiB reserved at 1024².
- **Flags / non-obvious knobs:** `runtime: vllm` is the family whose distribution + single-node
  launcher contract the command satisfies; `command:` runs a stdlib HTTP server (`POST /generate`,
  `GET /health`) out of a `diffusers>=0.41` / `transformers>=5.17` venv the mod stages on the image's
  own torch (`vllm/vllm-openai:v0.33.0`, re-pinned 2026-12-01; the venv's own `transformers>=5.17`
  satisfies the card's floor — the image's copy is unused). **VAE tiling OFF** (tiled decode → a
  pink seam column) and **`cpu_offload` OFF** (costs ~4× on a reference image);
  `--served-model-name` is rendered explicitly.
- **Status contract (2026-10-22):** `POST /generate` answers **400** with `{"error": …}` for a
  request this server cannot accept (bad JSON, non-object body, missing prompt, non-integer
  size/seed, `sigmas: []`, unreadable `image_path`, bad `Content-Length`) and **500** only for a
  fault of the server itself (no image returned, unwritable sample dir, missing
  `diffusers.utils.load_image`) — its traceback goes to the log, never to the client. `/health`
  reports `attempts`/`failed` alongside `requests`, so a serve rejecting everything cannot read as
  idle. Full table: [`mods/qwen-image-2.1-turbo-launcher/README.md`](mods/qwen-image-2.1-turbo-launcher/README.md).
- **Pool-era load trap, fixed in the launcher (2026-10-26, spares-lane):** under `HF_HUB_OFFLINE` a
  hub repo id resolves only through cache ref files, which the pool's plain `snapshots/<sha>` dirs
  do not carry — the first pool-era demo boot died `OfflineModeIsEnabled` / "not fully cached" at
  `from_pretrained` even with the 32.49 GB body resident. The launcher now binds `--model`/
  `--revision` to the full pinned snapshot dir itself (`resolve_snapshot`, fail-closed with the
  cache listing when the body is absent) and hands diffusers a local path — **pool bodies must be
  bound by snapshot path, not hub revision.** Receipt `~/benchmarks/spares-20261026/qwen-image-demo/`.
- **resolve_snapshot sweep over the other media arms (2026-10-26, spares-lane, owner survey answer
  9): the failure class is structurally absent from all three named arms — exempt with evidence, no
  code change.** `kokoro-82m-tts-cpu`: `distribution_config.models.enabled: false` and the weights
  are baked into the image — there is no HF resolution surface at all. `humanizer-12b-q6k-llamacpp`:
  llama.cpp runtime — sparkrun rebinds `-hf {model}` to the prepared snapshot path before render
  (every llama-cpp serve log shows `-m /cache/.../snapshots/<pin>/...`), so a hub-revision string
  never reaches the engine. `drama-3-35b-a3b-fp8-vllm-omni-tts`: the vLLM-Omni engine resolves the
  repo id itself and booted fine this window because **the pool repo carries `refs/main`** — the
  real root cause of the Qwen-Image failure: `hf download --revision <sha>` writes NO ref file
  (sha-pinned pool fetches have empty `refs/`), while main-refetched repos carry `refs/main` and
  offline default-main loads resolve. The pool's Qwen-Image refs/main was repaired in place to the
  pin and the constraint is recorded in the prefill ledger. The `resolve_snapshot` pattern stays
  where a Python launcher takes a repo id + revision (the qwen-image launcher — patched).
- **Measured:** 1024² / 8-step CFG=1 → **11.3–11.4 s** steady (a same-boot control on the 2048² run
  read 11.240 s ± 0.008); a reference image fed back for editing +3.5 s; same prompt+seed → a
  byte-identical PNG. **2048² cell closed 2026-10-18**: **53.24 s/image** (mean of 3, σ 0.20) — 4×
  the pixels for 4.74× the time — peak **56.51 GiB** alloc / 59.78 GiB reserved, node
  `MemAvailable` floor 53.8 GiB; the lane's ~26 s prediction is falsified 2.04×.
- **Step-count trap:** a non-null `num_inference_steps` is accepted silently and ignored (`12` still
  returned `steps: 8`: the pipeline is configured from the checkpoint's saved 8-step
  `sample_sigmas`) — since 2026-10-21 an explicit `sigmas` list does take, which is what makes the
  other schedules reachable at all.
- **Re-pin boot (2026-10-22, `.34`, `sparkrun_138e576f5771494d_8ed3ce77d78f`):** `/health` 200
  **222 s** after launch (188.9 s of it the pipeline load), `/v1/models` = the repo id, `torch
  2.13.0+cu130` / `diffusers 0.41.0` / `transformers 5.19.0`. The 1024² 8-step cell (same prompt and
  seed 42 as the 2026-10-21 reference) read **12.686 s** server / 13.019 s client, `steps: 8`,
  `sigmas_used: null`, peak **36.824 GiB** alloc / **37.648 GiB** reserved — identical to the
  `v0.30.0` cell — and produced a **byte-identical PNG (`e24f6e3a…`)**. The reason is visible in the
  images: `v0.30.0` and `v0.32.0` both ship **torch 2.13.0+cu130**, so this bump moves the vLLM
  wheel, not the torch build the mod stages on. A 4-step request on the same boot took the
  launcher's native path: `steps: 4`, `sigmas_used: [1.0, 0.944995, 0.861792, 0.414568]` (the saved
  8-point curve resampled, endpoints kept), **6.365 s**, same peak, PNG `2e41a540…` — which is the
  probe the `qwen-image-sigmas` mod used to exist for; the launcher's own `schedule_kwargs` now does
  it, and that mod's fail-closed anchor no longer matches the launcher (see the probe recipe's
  header). Receipt `head:~/benchmarks/vllm-032-20261022/qwen-image/`.
- **Hardened server re-verified live (2026-10-22, `.34`, same task id):** the 400/500 split and the
  `/health` counters boot and serve, not just stub-test. `/health` 200 at **207 s** (load 179.6 s,
  payload now carrying `attempts`/`failed`); the same 1024² 8-step seed-42 cell returned **200** at
  **12.311 s** server / 12.624 s client, `steps: 8`, `sigmas_used: null`, peak **36.824 / 37.648
  GiB**, and a **byte-identical PNG (`e24f6e3a…`)** — the success path did not move. Against the
  live serve, `{"sigmas": []}` and a missing `prompt` both answered **400** with their reason and no
  traceback (`generate rejected: …` + `400` in the serve log, zero `Traceback` lines), and `/health`
  then read `requests 1, attempts 3, failed 2`. Receipt
  `head:~/benchmarks/vllm-032-20261022/qwen-image-live/` (cell JSON, PNG, serve log, preflight).
- **A faster route exists and now ships as its own arm** (the next section; booted and measured
  2026-10-22 on `.35`): `vllm/vllm-omni:nightly` serves this checkpoint natively (its own
  `QwenImage21Pipeline`) at **8.66–8.75 s warm / 11.19 s cold** for the same 1024² 8-step image,
  **~24 % faster** than this arm's 11.49 s at *the same* peak memory (36.84 vs 36.82 GiB) — measured
  2026-10-21 on `.34`, one serve per route. Two properties stay attached to that route: its
  `num_inference_steps` is inert *and* its own
  `denoise_step_latency_ms` divides one total by the requested count (4/8/12 → the byte-identical
  PNG at 8.7 s while claiming 2164/1086/721 ms per step), and same seed ≠ same image (`38ce554a…`
  vs this arm's `e24f6e3a…`). **Both 8-step images were inspected at full resolution against the
  prompt**, whose string is identical in both recorded bodies (`cells-premod.json` cells 0–1 vs
  `vllm-omni/omni.json` cells 0–3: same `prompt`, 1024×1024, seed 42 — only the CFG spelling
  differs, `guidance_scale: 1.0` in the OMNI request vs CFG=1 from this arm's serve config, plus
  `use_kv_cache`, which is a launcher-only knob), so the divergence is a route property and not a
  request artifact; and it says `two-color screenprint`: this arm honors it — two inks, blue over
  orange on cream, correct spelling, crisp edges — and OMNI **violates** it, rendering `SPARKRUN` as
  a rainbow of many hues on white (correctly spelled and crisply edged, but not two inks). No
  blended glyphs or step-starvation artifacts in either, so the ~24 % win is real and defect-free;
  it is simply spent on the wrong instruction. **That is a prompt-adherence defect, not a style
  difference** — and it is scoped to one prompt, one seed, one image per route, so it is evidence
  against swapping on latency alone, **not** a measured general quality gap. **This arm stays the
   default**; the OMNI variant is a *different look* the owner likes — declined as an arm on
   2026-10-21, **reversed 2026-10-22 (`QUESTIONS.md` `#13`: "ship both")**, so that look now has its
   own arm below, booted 2026-10-22. The §6 "quality judged by eye" item stays open for
   **this** arm's gallery comparison. Notes:
   [`attic/explore/QWEN-IMAGE.md`](../../attic/explore/QWEN-IMAGE.md) §"vLLM-OMNI route".
- **Details:** [`attic/explore/QWEN-IMAGE.md`](../../attic/explore/QWEN-IMAGE.md).

## [qwen-image-2.1-turbo-7b-bf16-vllm-omni](qwen-image-2.1-turbo-7b-bf16-vllm-omni.yaml)

vLLM-Omni + [`recipes/media/mods/vllm-omni-metrics-bridge`](mods/vllm-omni-metrics-bridge) (metrics
bridge only) · **1 node (TP=1)** · **booted and measured 2026-10-22 (`.35`)**, four acceptance cells
closed.

> **LICENSE — NON-COMMERCIAL ONLY.** Same checkpoint as the Diffusers arm, and the license follows
> the checkpoint, not the engine: `Qwen/Qwen-Image-2.1-Turbo` is under the **Qwen Research License
> Agreement** (card `license: other`, `license_name: qwen-research`), **FOR NON-COMMERCIAL PURPOSES
> ONLY** — neither weights nor generated images may be used commercially. Read the sibling arm's
> banner above for the full note; the recipe repeats it.

- **Model:** `Qwen/Qwen-Image-2.1-Turbo` (pinned `fc13ba1986`) — the same 8-step distilled,
  CFG=1 checkpoint and revision as the Diffusers arm, so the two arms differ only in route.
- **Engine:** `vllm/vllm-omni:nightly-0c5dab18…@sha256:84f7a372…`, **digest-pinned**, forward-moved
  2026-11-07 from `nightly-15bce345…@sha256:f3473cb3…` (arm64 child `sha256:6159e986…`) and booted on
  the new digest (§Repin boot results). The moved-*from* build was `vllm_omni
  0.32.0rc2.dev29+g15bce3458` — the version the OMNI measurement and the drama-3 `.34` boot both read,
  and the one **every cell below was taken on**; the new build reads `dev311` and its first request is
  13.655 s (one sample), so the warm band here is not yet re-measured on it. **The pipeline is in the
  image**, verified 2026-10-22 without running a container: exporting the pinned image's rootfs and
  reading it shows `vllm_omni/diffusion/registry.py` mapping `QwenImage21Pipeline` →
  `qwen_image_21` / `pipeline_qwen_image_21` / `QwenImage21Pipeline`, and
  `models/qwen_image_21/pipeline_qwen_image_21.py:297` defining that class. No engine shim and no
  staged venv are needed — the only mod this arm ships is the metrics-bridge wrapper below.
- **Tag trap, the reason for the pin:** `vllm/vllm-omni:latest` is 0.31.0rc1 and its diffusion
  registry has **`QwenImagePipeline` only**, while the checkpoint's `model_index.json` declares
  `_class_name: QwenImage21Pipeline` — a guaranteed dead boot, not a degraded one.
- **Command / surface:** `vllm-omni serve {model} --omni --served-model-name
  Qwen/Qwen-Image-2.1-Turbo`; `POST /v1/images/generations` is the generation endpoint and `/health`
  answers `{"status":"healthy"}`, so `readiness.inference: false`. `stage_init_timeout: 900` ships
  because the measured TTR is ~4 min against the engine's 300 s stage default.
- **Metrics bridge:** the command now runs through `mods/vllm-omni-metrics-bridge`'s wrapper
  (`python3 /workspace/mods/vllm-omni-metrics-bridge/launcher.py serve …`), which forwards the line
  verbatim and reprints `/metrics` in the four log shapes the monitor scrapes — a diffusion serve logs
  none of them. Namespace-agnostic on purpose (this arm's families are `vllm_omni:`, the engine's
  `vllm:`), fail-open (an absent series prints nothing), `OMNI_METRICS_BRIDGE=0` disables it.
  **Booted through the wrapper 2026-11-07, but no `/metrics` scrape ran**, so the `metrics bridge:
  matched …` line is still unread: the wrapper prints only what a scrape returns. `Running`/`Waiting`
  are the only cells this arm can honestly fill — it reports no token counters, so no throughput line.
- **Measured on this arm's own boots** — 2026-10-22, `.35`, task
  `sparkrun_ff85d35d30f290e3_64af2f7668b6` twice (`~/benchmarks/omni-qwen-image-20261022/`): TTR
  **251 s cold** (container start → `/v1/models` naming the served id; `StartedAt` 19:22:28.978Z,
  `Application startup complete` 19:26:34, weights 30.21 GiB in 214.6 s, engine init 229.87 s) and
  **209.2 s warm** on a second boot taken through sparkrun's own readiness gate
  (`container-start TTR port-open 209.181s, HTTP-ready 209.217s`, weights in 181.75 s, engine init
  193.25 s), both against `stage_init_timeout: 900`. The load line reads
  `model_class_name='QwenImage21Pipeline'` on both boots and the attention backend resolved to
  `CUDNN_ATTN` (Blackwell sm_121, cuDNN 92000, head_dim 128). 1024² 8-step seed 42: **10.995 /
  11.084 s first request after readiness**, then **8.610–8.704 s warm** (six requests across the two
  boots, mean 8.652; server `stage_gen_time_ms` 8,492–8,589 ms) — inside the research band and
  slightly under it. **Peak memory 35,748 MB = 34.91 GiB** (engine gauge
  `vllm_omni:peak_memory_mb{stage="0"}`; 30.42 GiB process-scoped after load), lower than the
  research boot's 37,726 MB at the same request shape. **Ten requests — seven on the first boot,
  three on the second — returned one byte-identical PNG**
  (`49927f99993c8c0fb1e8db646ce6f10880e16597028a5102a0773c00dcd9508e`, 4,196,804 B), so a seeded
  render is reproducible **across boots on this node**, not only within one process. It is still not
  reproducible **across serves**: the 2026-10-21 research serve returned `38ce554a…45704690` for the
  identical request body, and since two of this arm's boots agree with each other the difference sits
  between the two serves (the research one was a plain `docker run` without `--revision`), not in
  boot-to-boot memory layout — cause unestablished, image hash therefore a provenance stamp for a
  serve rather than a cross-serve check.
- **Measured — research receipt (route comparison, 2026-10-21)** (one serve per route, same
  prompt and seed 42, 1024² 8-step): **8.66–8.75 s warm / 11.19 s cold** against the Diffusers arm's
  11.49 / 12.64 s — **~24 % faster**, 1.08 vs 1.43 s per step — at the **same** peak memory
  (36.84 GiB `vllm_omni:peak_memory_mb{stage="0"}` = 37,726 MB vs 36.82 GiB torch alloc). Receipt
  `head:~/benchmarks/media-gen-20261021/vllm-omni/` (`REPORT.md`, `omni.json`, `omni-warm8.json`);
  numbers and route in [`attic/explore/QWEN-IMAGE.md`](../../attic/explore/QWEN-IMAGE.md)
  §"vLLM-OMNI route".
- **The inert step knob — re-verified by hash on this engine version, not repeated from memory.**
  `num_inference_steps` 4 / 8 / 12 at seed 42 returned the **byte-identical PNG** (same hash, same
  4,196,804 B) in 8.594 / 8.644 / 8.622 s, while the engine's claimed `denoise_step_latency_ms` fell
  **2,124.6 → 1,064.5 → 711.0 ms** — one total divided by the requested count, so asking for more
  steps makes each step *look* cheaper. There is no working 4-step or 12-step cell on this route.
- **Adherence defect — this arm ships with a caveat, not a clean bill.** Both 8-step PNGs were
  inspected at full resolution against the prompt, whose string is identical in both recorded
  request bodies. It says `two-color screenprint`: the Diffusers render honors it (two inks, blue
  over orange on cream), and OMNI **violates** it — `SPARKRUN` in a rainbow of many hues on white,
  correctly spelled and crisply edged, but not two inks. That is a **prompt-adherence defect, not a
  style difference**, and the earlier reading of it as "composition" was wrong about the constraint.
  Scope: one prompt, one seed, one image per route — evidence against swapping on latency alone,
  **not** a measured general quality gap (no multi-prompt adherence battery was run). Owner decision
  2026-10-22 (`QUESTIONS.md` `#13`): **ship both looks** as separate arms. Re-reviewed on this arm's
  own boot (2026-10-22, `.35`, `cold-0.png`): the render **reproduces the defect** — single-line
  `SPARKRUN` on white, each glyph a different ink, spelling correct and edges crisp; chromatic
  pixels (12 % of the frame) fall into **6 hue families with no dominant one** (red/orange 27.8 %,
  cyan 25.1 %, magenta 23.7 %, yellow-orange 12.7 %, blue 10.7 %). So the arm ships with this defect
  as its caveat, unchanged.
- **Acceptance closed 2026-10-22 (`.35`) — all four cells pass.** This recipe file was booted twice
  on that node with `-H <node-ip>` (once detached for timing, once through sparkrun's readiness
  gate) and stopped by its task id each time (`docker ps -aq` = 0 on the node afterwards):
  1. readiness gated on `/health` + `/v1/models` naming `Qwen/Qwen-Image-2.1-Turbo`, and the
     **engine's own load line names `QwenImage21Pipeline`** — the identity gate, not a file listing;
     the shipped `readiness:` block also resolves on its own (sparkrun reported `HTTP-ready
     209.217s`, `TTFT not applicable (inference disabled)`, no timeout);
  2. the 1024² 8-step seed-42 re-render read **8.610–8.704 s warm** over six requests on the two
     boots, inside the 8.66–8.75 s research band, so the pin has not drifted in speed (the first
     request of a boot costs ~11.0–11.1 s: lazy regional `torch.compile` fires there);
  3. the two-color screenprint prompt re-rendered and reviewed at full resolution — **same defect**
     (see above), not a resolution, so the row still ships with the caveat;
  4. cold TTR **251 s** (warm boot **209.2 s**) against `stage_init_timeout: 900` — the 900 s stage
     budget is comfortable, and the engine's own 300 s default would also have covered these boots
     (load+init 229.9 s cold / 193.3 s warm), but only by 70 s on the cold one.
  One property to keep beside the numbers: the seeded PNG is byte-identical **across boots on this
  node** (10/10 here) but **not across serves** — the 2026-10-21 research serve returned
  `38ce554a…` for the same request body, so an image hash is a provenance stamp for one serve, not a
  reproducibility check. Receipt: `~/benchmarks/omni-qwen-image-20261022/` (`SUMMARY.md`,
  `serve.log`/`serve2.log`, per-cell JSON, ten PNGs, `/metrics` peak gauge).

## [kromoss-mossimage-5b-bf16-diffusers-script](kromoss-mossimage-5b-bf16-diffusers-script.yaml)

diffusers' custom `MOSSImagePipeline` + [`recipes/media/mods/kromoss-launcher`](mods/kromoss-launcher) ·
**1 node** · **measured 2026-10-24 on `.30`, shipped 2026-10-25**.

- **Model:** `lodestones/Kromoss`, a 5.08B-param MOSS-Image text-to-image full fine-tune
  (base `OpenMOSS-Team/MOSS-Image-Base`, 1024 px, Qwen3.5-9B text encoder + FLUX.2-small VAE
  decoder), Apache-2.0 (weights and the bundled pipeline code). No sglang/vLLM engine serves the
  checkpoint: the pipeline file ships inside it and loads via
  `custom_pipeline="pipeline_moss_image"` + `trust_remote_code=True`; the mod stages a
  diffusers ≥ 0.41 / transformers ≥ 5.17 venv on the image's own torch.
- **Measured cells** (receipt `head:~/benchmarks/tp4-lane-20261024/kromoss/` — `REPORT.md`,
  3 PNGs, `boot9-serve.log`): control 1024² 50-step CFG-3 `uncond_skip_layers=[22]` =
  **143.884 s** (2.88 s/step, peak alloc 28.19 GiB); fast cell with `8-steps-dmd2-lora`
  applied UNMERGED via the card's own forward-hook recipe = **18.341 s** at 8 steps CFG-1
  (2.29 s/step, 252 modules hooked, peak 26.44 GiB). **The step knob is proven live.**
  Pass `-o lora=/cache/huggingface/hub/models--lodestones--Kromoss/snapshots/
  a4fe97449297af2e3be7841e1c18e431f3b06031/8-steps-dmd2-lora.safetensors` for the fast
  cell; the default runs the plain control.
- **Not measured:** image-quality scoring (the lane has no image instrument) and the
  int8_convrot single-file route — expected kernel-dead on sm_121 (same ConvRot-W8A8 class
  MiniMax-H3's INT8 boot verified as rejected), so it is not staged.

## [moss-image-sft-5b-bf16-diffusers-script](moss-image-sft-5b-bf16-diffusers-script.yaml)

diffusers' custom `MOSSImagePipeline` + [`recipes/media/mods/kromoss-launcher`](mods/kromoss-launcher) ·
**1 node** · **authored 2026-11-22, NOT booted**.

- **Model:** `OpenMOSS-Team/MOSS-Image-SFT` (pinned `f972bd4b…`), the vendor's own 5.08B-param
  MOSS-Image text-to-image checkpoint — Qwen3.5-9B text encoder + FLUX.2-small VAE decoder, 1024 px,
  **Apache-2.0** with no banner, no revenue threshold and no non-commercial clause. This is the
  checkpoint the §media probe names as the serving half of the vendor pair
  (`mad-science/TODO.md` §media); `kromoss-mossimage-5b-bf16-diffusers-script` above is
  `lodestones/Kromoss`, a fine-tune of the pair's Base checkpoint, so the two are different weights
  on the same pipeline.
- **Weights:** 27.23 GB — transformer 10.16 + text encoder 16.79 + VAE 0.25; the text encoder is the
  larger half. ~30–36 GiB peak expected [INFERENCE, scaled from the Qwen-Image arm's 36.85 GiB at
  32.5 GB of weights]; nothing is memory-blocked on one node.
- **Sampling is the card's control, not a distilled path:** flow-matching Euler, shift 5.0,
  **50 steps at CFG 3.0 with `uncond_skip_layers=[22]`** — two transformer forwards per step, ~100
  DiT forwards per image — so the step count is this arm's latency lever, not quantisation. A DMD or
  turbo LoRA is a later cell: `-o lora=<path>` applies one unmerged through the launcher's
  forward-hook recipe (unverified against this checkpoint's LoRA keys).
- **Engine:** the Kromoss launcher unchanged — its venv already clears the card's floors
  (diffusers 0.41 / transformers 5.19 / torch 2.13.0+cu130), so this arm costs a recipe, not a new
  mod. The server's `--sample-prefix` names this arm's PNGs `moss-image-sft-*` so a shared sample
  dir cannot mix the two arms' receipts.
- **Two attempts on `.30` (2026-11-22) died before a render, both in the loader.** The first hit
  `PermissionError` on `flashinfer_jit.log`: the engine gate imports diffusers (→ flashinfer) as
  root while the serve runs as the pool user, so the launcher now repairs that cache around its gate.
  The second logged `Expected types for transformer: (<class …>,), got <class …>` — diffusers 0.43
  re-executes the custom module file on every class lookup, so the transformer had a second identity
  — and the launcher now executes that module once and builds the pipeline from its namespace.
- **Not measured:** every cell — TTR, s/image, peak and the step-knob hash.

## [audio8-realistic-air-0.6b-bf16-transformers-tts](audio8-realistic-air-0.6b-bf16-transformers-tts.yaml)

the repo's custom Transformers code + [`recipes/media/mods/audio8-tts-server`](mods/audio8-tts-server) ·
**1 node** · **authored 2026-11-22, NOT booted**.

- **Model:** `Edge0/Audio8-TTS-Realistic-Air` (pinned `6bf7a980…`), **Apache-2.0, ungated** — 0.6B
  DualAR TTS (slow semantic AR + fast AR, after Fish-Audio S2 Pro) with a bundled 44.1 kHz codec:
  1.20 GB bf16 `model.safetensors` + 1.35 GB `codec.pth`, 2.39 GiB in the repo, 23 languages,
  zero-shot cloning from a reference clip plus its exact transcript, or no reference at all.
- **Engine — the route the survey left open, decided by the card's own ceiling.** The engine is the
  repo's custom Transformers code (`auto_map` → `ArkttsModel`, `trust_remote_code` required) under a
  staged venv, and the venv pins **transformers 4.57.x** because the card's floor is
  `>=4.57.0,<5` — the sibling diffusers arms' 5.x venv cannot serve it. The card's SGLang Omni
  adapter is not in the fleet pins (the survey's finding) and the `llama-cpp/` F32 bundle needs a
  patched native runtime built from the vendor's GitHub source, so neither is taken.
- **Surface:** the lane's TTS contract, `POST /v1/audio/speech` → 44.1 kHz mono 16-bit WAV, with
  optional `reference_audio` + `reference_text` for cloning. A reference clip must be 44.1 kHz mono:
  the repo's processor reaches for torchaudio only to resample, and this venv deliberately does not
  install it (it would pull its own torch over the image's cu130 build).
- **Not measured:** every cell — no RTF, no wav round-trip, no whistle WER. The card's Seed-TTS
  1.25 % EN/ZH error is the vendor's number, not this lane's.

## [idol-1.8b-bf16-3dgs-script](idol-1.8b-bf16-3dgs-script.yaml)

idol SDK (`python -m idol.sample`; no serving engine) + [`recipes/media/mods/idol-3dgs-launcher`](mods/idol-3dgs-launcher) ·
**1 node (TP=1)** · **authored 2026-11-08, booted 2026-12-02 on `.33`**.

> **LICENSE — EVAL-ONLY.** `speridlabs/idol`'s own weights are Apache-2.0, but the arm is not
> apache-cleared: the two image encoders it reads through carry their own terms.
> `facebook/dinov3-vith16plus-pretrain-lvd1689m` is under the **DINOv3 License** (card `license: other`,
> `license_name: dinov3-license`), and `black-forest-labs/FLUX.2-dev` — of which only the `vae/`
> subfolder is loaded — is under the **FLUX.2 [dev] Non-Commercial License** (card `license: other`,
> `license_name: flux-non-commercial-license`). **NON-COMMERCIAL: neither the weights nor any splat
> this arm generates may be used commercially.** A recipe ships repo ids, not weights; the terms travel
> with the artifacts to whoever runs it.

- **Model:** `speridlabs/idol` (pinned `2731c2291f…`, `gated: false`, apache-2.0) — one image in, up to
  **1,048,576 3D Gaussians** out as a standard 3DGS `.ply` with the unseen sides invented, plus
  `<name>_input.png` (the 1024 px image the model saw) and `<name>_camera.json`. `--seed 42` returns
  the same object. The pipeline is ~1.80B parameters over six components: DiT denoiser 370.6M, octree
  decoder 50.8M, Gaussian decoder 237.3M, BiRefNet 220.7M, DINOv3 ViT-H+/16 840.6M, FLUX.2 VAE 84.1M —
  3.7–4.4 GB of weights in VRAM and **7.2 GB peak** (card). The five repo weight files are **3.08 GB**
  (`denoiser` 1.48 GB, `decoder_gs` 949.1 MB, `birefnet` 444.5 MB, `decoder` 203.2 MB, `config.json`),
  so the card's "~3 GB" checks out against the file listing.
- **Engine / staging:** no sglang/vLLM route exists; `runtime: vllm` is the launcher contract the
  sibling script arms use. The mod pins the SDK at commit `4702a7f0` (archive tarball — no git in the
  image, no PyPI release), stages it **`--no-deps`** into `/cache/runtime/idol/venv`
  (`--system-site-packages`) beside diffusers ≥ 0.41, transformers ≥ 5.17, tensordict ≥ 0.8, plyfile,
  accelerate and safetensors, and installs torchvision only when the image lacks it. Each floor was
  probed, not read off the card: diffusers 0.41.0's wheel carries `AutoencoderKLFlux2` (the FLUX.2 VAE
  class the SDK imports), transformers 4.56 **and** 5.x both map `dinov3_vit` → `DINOv3ViTModel`, and
  tensordict 0.15.5 is a `py3-none-any` wheel declaring `torch>=2.11` — pure Python, so nothing builds
  on the launch path.
- **Torch build, the sm_121 discriminator:** the pinned image is
  `vllm/vllm-openai:v0.33.0@sha256:d825baf9…`, the lane's arm64 cu130 base that both Diffusers arms and
  the LTX arm already carry; it ships **torch 2.14.0+cu130 and no torchvision** (read from the image
  and its first idol boot, 2026-12-02; the 2026-10-22 qwen-image re-pin boot measured 0.32.0's torch
  2.13.0+cu130), and 0.32.0 renders on GB10 sm_121 on this lane's own receipts.
  Idol compiles no CUDA kernel:
  `idol/models/layers.py` imports flash-attn only if it is installed and otherwise uses PyTorch SDPA,
  and the default `optimize` path swaps in the cuDNN attention kernel plus TF32 matmuls — the same
  `CUDNN_ATTN` backend the vllm-omni arm recorded on sm_121/cuDNN 92000. So **no sm_121 build sits on
  the critical path**; if `torch.compile` ever fails there, `-o optimize=0` runs the eager route at the
  same output quality. torchvision is pinned to 0.29.0 (the release whose `torch==2.14.0` requirement
  matches the image's re-pinned torch, and the version vLLM 0.33.0 itself requires) and installed
  `--no-deps`; the mod asserts the image's torch version is unchanged after staging. The 0.28.0 pin
  was written against the 0.32.0 image and broke the first boot: with torch 2.14.0 it registers no
  `torchvision::nms`, and 0.29 also renamed `ops/deform_conv2d.py` to `ops/deform_conv.py`, so the
  mod's torchvision gate imports the function (`from torchvision.ops import deform_conv2d`).
- **Trial shape:** the command runs the SDK on the tracked fixture **before the port binds** — the
  mod's `server.py` execs `python -m idol.sample` with inherited stdio, so the SDK's own progress and
  any gate error land verbatim in the serve log, and a non-zero sampler exit leaves the launch unready
  instead of starting a server that cannot sample. It then checks the `.ply` header for the 3DGS
  property set and serves `/health` (wall seconds, `.ply` bytes, Gaussian count) and `/v1/models`.
  The fixture is tracked (`fixtures/idol-fixture-rgba.png`, 3,756 B, 512×512 RGBA, 47,530 opaque px):
  it carries a real alpha channel, which the SDK's preprocess takes as-is and skips BiRefNet on, so the
  trial measures the pipeline, not a background-removal guess.
- **Staging prerequisite (not a defect):** the WOPR profile sets `distribution.model.enabled: false` and
  the container runs `HF_HUB_OFFLINE=1`, so **nothing is fetched at launch**. The pool must already hold
  `speridlabs/idol` plus both encoders, each fetched **by branch so `refs/main` exists** — a
  `hf download --revision <sha>` writes no ref file, and the SDK resolves both encoders by repo id with
  no revision, which in offline mode reads `refs/main` (the same pool trap the Qwen-Image launcher
  documents). **Pool state, read on the head 2026-12-01 (`/mnt/beegfs/huggingface/hub`):**
  `models--speridlabs--idol` holds snapshot `2731c2291f…` — the recipe's pin — with all five files at
  their Hub-listed byte sizes (3,006,827 KB = 3.08 GB). The DINOv3 encoder is staged from the gate-free
  mirror `bschooled/dinov3-vith16plus-pretrain-lvd1689m` at `13ba4c85…` (3.13 GiB; `model.safetensors`
  is 3,362,432,800 B and its on-disk sha256 is `3e1d4d18…`, Meta's own LFS oid) and
  `models--facebook--dinov3-vith16plus-pretrain-lvd1689m` now carries that revision's `refs/main` plus a
  `snapshots/13ba4c85…` symlink into the mirror, so the repo id written in idol's `config.json` resolves
  offline without touching Meta's gate. `models--black-forest-labs--FLUX.2-dev` holds `vae/config.json`
  and `vae/diffusion_pytorch_model.safetensors` (336,214,326 B) at `e8af80c9…`. The mod gates the mirror
  by revision and by LFS oid (the cache blob name *is* the content hash), the loader id by the oid it
  resolves to, and the FLUX subfolder by file presence — each failure naming its own `hf download`.
  Before 2026-12-01 both encoder repos were `refs/`-only stubs (a ref file with no body: a resolution
  that was refused, not a download in progress), which is what the mod's gates now catch. Reading the
  pool offline: `hf download … --local-dir` is **not** a cache probe — it resolves the revision over the
  API first and fails `Local entry not found` under `HF_HUB_OFFLINE=1` even for a fully staged repo;
  `huggingface_hub.try_to_load_from_cache` (what `from_pretrained` uses) is the honest check.
- **Boot (2026-12-02, `.33`, first receipt):** `sparkrun run
  recipes/media/idol-1.8b-bf16-3dgs-script.yaml --cluster WOPR -H .33` reached HTTP-ready in
  **101.6 s** from container start (46.6 s of run/launch before the container; the mod staged its
  venv in 26.4 s) and the SDK sampled the fixture in **67.994 s** — 50 steps at 1.33 it/s after an
  11.6 s first step (torch.compile), 615 weight tensors loaded in ~2 s from the BeeGFS cache. The
  `.ply` is a real 3DGS file: 262,144 vertices, 17,826,208 B, the full property set
  (`x y z nx ny nz f_dc_0..2 opacity scale_0..2 rot_0..3`), plus `_input.png` (55,137 B) and
  `_camera.json` (112 B); `/health` carried the same cell (`wall_s 67.994`, `gaussians 262144`,
  `failed 0`) and `/v1/models` answered `speridlabs/idol`. Job `5169e30a74eabf66_12c42990e7e0`,
  stopped by that literal id; `.33` back to zero containers. Receipt
  `head:~/benchmarks/idol-20261202/`. The encoder gate is satisfied from content alone: the pool's
  mirror resolves under Meta's repo id at the pinned LFS oid (previous bullet), so no gate is
  touched. The first boot found and the mod now fixes three defects: the torchvision pin
  (0.28.0 → 0.29.0, above), a repo id in `{model}` — WOPR's `distribution.model.enabled: false`
  leaves it the repo id, so `server.py` resolves it offline from the pool and still hands the SDK a
  directory — and a root-owned `FLASHINFER_CACHE_DIR` the serve user could not write (the mod now
  stages it under its reowned runtime dir). The engine gate also logs its traceback now instead of a
  bare `gate FAILED`.
- **Measured / not measured:** the cells are the `.ply`'s validity, its Gaussian count, wall seconds
  and TTR. Peak VRAM was not sampled (the card's 7.2 GB is the only figure), and the registry has no
  3D-splat quality instrument — the card's 1 × H100 table (6.8 s at 50 steps) is not a GB10
  comparison.

## zz-qwen-image-2.1-turbo-4step-diffusers-script — retired 2026-12-22

**Retired to [`attic/media/zz-qwen-image-2.1-turbo-4step-diffusers-script.yaml`](../../attic/media/zz-qwen-image-2.1-turbo-4step-diffusers-script.yaml) on 2026-12-22** ([manifest](../../attic/media/ARMS-MANIFEST.md)) as a duplicate probe: the launcher's native `sigmas` path is now its sole schedule, so a separate 4-step recipe no longer adds a route.

diffusers engine + [`recipes/media/mods/qwen-image-2.1-turbo-launcher`](mods/qwen-image-2.1-turbo-launcher) ·
**1 node** · **probe recipe, not shipped, no index row**.

Same image and checkpoint as the shipped arm (read its license banner: Qwen Research License,
NON-COMMERCIAL ONLY), but the serve command exercises the launcher's `sigmas` field (and a
`num_inference_steps` that resamples the checkpoint's grid) instead of silently ignoring the step
count. It used to run a second server generated by [`attic/media/mods/qwen-image-sigmas`](../../attic/media/mods/qwen-image-sigmas);
that mod's fail-closed patch anchors the pre-2026-10-21 step plumbing and refuses to launch against
the launcher's `schedule_kwargs`, so the native path is the one source of the schedule now. The
4-step cell measured **6.365 s** on the shipped arm's re-pin boot (see above).

## [ltx-2.5-22b-nvfp4-t2v-comfyui-script](ltx-2.5-22b-nvfp4-t2v-comfyui-script.yaml)

ComfyUI v0.34.0 (no `sglang`/vLLM engine serves it) + [`recipes/media/mods/ltx-25-launcher`](mods/ltx-25-launcher) ·
**1 node** · **booted 2026-10-21 on `.35` — first receipt**.

> **LICENSE — read before shipping outputs.** `Lightricks/LTX-2.5` is under the
> **ltx-2.x-community-license-agreement** (card `license: other`): free commercial use for a
> Commercial Entity below a $10M annual-revenue threshold — read
> <https://github.com/Lightricks/LTX-2/blob/main/LICENSE-2_x>. The repo is **`gated: auto`**: each
> node needs an `HF_TOKEN` whose account accepted the release. A recipe ships a repo id, not weights.

- **Model:** `Lightricks/LTX-2.5` (pinned `49b093a3`) — 22B distilled DiT (nvfp4) + Gemma-4-12B text
  encoder (comfy-int8) + video/audio VAEs + x2 latent upscaler, **36.9 GB**.
- **Engine / staging:** the recipe pins the media-gen lane's arm64 cu130 base
  (`vllm/vllm-openai:v0.33.0@sha256:d825baf9…`, re-pinned 2026-12-01 from `v0.32.0@sha256:befccf0e…`) and
  the mod stages ComfyUI v0.34.0 plus its package set and a torch venv (resolved
  `torch 2.14.1+cu130`, `comfy-kitchen 0.2.31`), then the five gated weight files — detached,
  because the 600 s `pre_exec` hook cannot hold a 36.9 GB fetch. `runtime: vllm` is only the
  launcher/distribution contract.
- **Re-pin boot (2026-10-22, `.34`, clock-capped, `sparkrun_14f1a40e099ae86c_8ed3ce77d78f`):**
  `/health` 200 **233 s** after launch (68 s engine install/verify, weights from the node cache),
  `/v1/models` = `Lightricks/LTX-2.5`. One T2V cell (1344×768, 121 frames, 24 fps, seed 42): **wall
  98.24 s**, peak **81.77 GiB**, `status success`, 1,569,011 B mp4 (`0aa0ff1994…`; `avc1` 121
  samples + `mp4a`). The engine bump is inert here by construction — the mod stages its own torch
  venv on the image — and the 2026-10-21 cells were 100.13 s / 84.00 GiB, so this is parity, not a
  new measurement: that receipt used the workflow template's own prompt while this cell used a plain
  one. Receipt `head:~/benchmarks/vllm-032-20261022/RECEIPT-media-and-ltx.md`.
- **Flags / non-obvious knobs:** `distribution_config.models.enabled: false` (sparkrun's anonymous
  distribution cannot fetch a gated repo); `readiness.inference: false`, `port_timeout_s: 3600`
  (cold stage); `entrypoint: ""` clears the image's `vllm serve`; `--served-model-name` rendered
  explicitly so `/v1/models` answers the repo id. **sparkrun injects `HF_HUB_OFFLINE=1`** — the mod
  sets it to 0 for its own fetch (an `unset` inside the `hf` CLI wrapper was not enough).
- **Measured 2026-10-21, `.35`, clock-capped at 2200 MHz**, one boot, seeds 42 then 44 (a same-seed
  rerun is fully cached at 0.01 s), prompt = the template's own positive text, 1344×768 / 121
  frames / 24 fps:

  | cell | wall | peak GiB | output |
  |---|---|---|---|
  | cold (model load in) | **100.13 s** | 84.00 | h264 1344×768, 121 f, 5.0417 s + AAC 5.010 s, 848 KB |
  | warm (seed 44) | **78.1 s** | 83.45 | same container, 1.09 MB |

  Both land on the runbook's own cells (cold 100.3 s, warm 78.1 s, peak 83.6 GiB). The frames are
  real content (luma 96.6 / 166.5 / 164.3 at f0/f60/f120; frame-to-frame Δ 0 / 79.6 / 14.3) and the
  audio is not silent (max −26 dB, RMS −43.8 dB). Cold stage: ComfyUI + venv in 121 s, then 36.9 GB
  of weights in 148 s. Receipt `~/benchmarks/ltx25-recipe-20261021/`.
- **Details:** [`ltx-2.5-runbook/README.md`](ltx-2.5-runbook/README.md),
  [`mods/ltx-25-launcher/README.md`](mods/ltx-25-launcher/README.md).

## LTX-2.5 measured cells (runbook)

`Lightricks/LTX-2.5` (video+audio world model, 22B distilled DiT + Gemma-4-12B encoder) is measured
in the runbook at [`ltx-2.5-runbook/README.md`](ltx-2.5-runbook/README.md); its T2V cell now ships as
the recipe above — the I2V and FLF2V templates and the 4K/50 preset are measured on the **runbook
only**, not on the recipe, which serves T2V. Weights ≈36.9 GB; T2V/I2V run the two-stage shape
(8-step @ 672×384 → `LTXVLatentUpsampler` ×2 → 3-step refine @ 1344×768); license
`ltx-2.x-community-license-agreement` (free below a $10M-revenue Commercial Entity threshold).
Lane notes: [`attic/explore/LTX-25.md`](../../attic/explore/LTX-25.md).

**Cells measured 2026-10-18** on `.34` (clock cap 2200 MHz; seeds 42 then 44 — a same-seed rerun is
fully cached at 0.01 s, so the second seed is the first non-cached rep). 1344×768 / 121 frames / 24
fps unless noted. Receipt `~/benchmarks/ltx25-20261018/REPORT.md`.

| cell | template | warm s/clip | peak GiB | what the output actually decodes to |
|---|---|---|---|---|
| T2V control | `video_ltx2_5_t2v.json` | **78.1** | 83.70 | h264 1344×768, 121 frames, 5.0417 s + AAC 5.010 s; frame at t=1.0 s decodes to a PNG (`4da91f2a…`) |
| I2V | `video_ltx2_5_i2v.json` | **84.3** (**+7.9 %**) | 83.79 | same container; frame 0 vs the start image MAD **4.1** (0–255) → the guide is applied, not merely "it decoded" |
| FLF2V | `video_ltx2_5_flf2v.json` | **120.2** (**+54 %**) | 81.94 | same container; frame 0 MAD **7.8** vs start / 59.5 vs end, frame 120 MAD **16.9** vs end / 59.1 vs start → both guides land |
| 4K / 50 fps | `video_ltx2_5_t2v.json`, 3840×2160, 249 f | **OOM** | **121.16 of 121** | **no output** — killed at the ×2 latent upscale |

- **The T2V baseline is 78.1 s, not the recorded 80.1 s** — same cell, same cap, resident weights:
  **−2.5 %** on the 2026-10-14 `.35` figure, so 78.1 is the number to compare against.
- **FLF2V is slower by mechanism, not regression:** that template has no `LTXVLatentUpsampler`, so
  the guides ride one full-res 8-step pass (76.9 s @ 9.6 s/it at 1344×768) instead of half-res
  8-step + 3-step refine — ~1.5× the T2V wall for the same output size.
- **4K/50 is a measured ceiling, not an untried preset:** stage 1 completed (8/8, 461.3 s @ 57.7
  s/it at the 1920×1080 latent, 249 f) and the process died right after `Requested to load
  LatentUpsampler` with 590 `NV_ERR_NO_MEMORY` kernel lines, at **121.16 GiB of 121** (85.0 GiB
  steady in stage 1, weights-only baseline 78.4 → not a two-tenant artifact). The node stayed up: a
  process kill, not a node loss. 3840×2160×249 does not fit one GB10 with this template.
- **Cold rep = 204.3 s is an upper bound** (it overlapped a peer's serve; model load 25 s, first
  sampler step 12 s, cold tiled VAE decode 82.7 s vs 43.5 s warm). It decodes to the same frame hash
  as the resident-model seed-42 rep — content is seed-deterministic, the h264 mux is not.

## zz-minimax-h3-fl2va-t2va-sglang — retired 2026-12-22

**Retired to [`attic/media/zz-minimax-h3-fl2va-t2va-sglang.yaml`](../../attic/media/zz-minimax-h3-fl2va-t2va-sglang.yaml) on 2026-12-22** ([manifest](../../attic/media/ARMS-MANIFEST.md)). The 2026-12-02 manual boot is an **uninstrumented single-request feasibility probe, not a serving benchmark**: one 1344x768/4 s/4-step t2va clip in 200 s, one seed, no cold/warm passes. **No quality instrument exists** (the single MP4's h264/yuv420p 24 fps + 32 kHz stereo AAC delivery is a format check, not a quality axis), and the territorial license permits deployment only outside the Excluded Territories, so no valid measured cell could be recorded here. The only factory receipt, `rcpt-0ea66c6082d1` (item `item-00317e6a65e0`, node-30), is `preflight_failed`, `measured=0`: BeeGFS snapshot preflight found node-30's snapshot directory absent, so the serve never launched — an environmental/cache failure, not a negative serving verdict.

SGLang diffusion · **1 node** · **booted 2026-12-02 on `lmsysorg/sglang:v1.0.0-cu130`** — TTR 675 s
(warmup included), one t2va request `completed` in 200 s. Not a cell: 4 denoise steps, one seed.


> **LICENSE — territorial condition.** `MiniMaxAI/MiniMax-H3` is under the **MiniMax H3 Community
> License Agreement** (`license: other`). It is not a revenue license and not an open license: the
> **Excluded Territories** are the European Union, the United Kingdom, the Republic of Korea and the
> United States of America (`LICENSE:3`, `:5`), and use outside the Applicable Territory is
> prohibited (`LICENSE:42`). **The owner's decision is that this arm runs at a non-US site, where
> the condition is met by the deployment location** — a boot is permitted at a non-US site and NOT
> permitted at a US site. **SETTLED 2026-11-22: authoring a recipe and R&D about the model do not
> trigger the territorial exclusion — recipes are allowed** (the owner relayed MiniMax's lawyers'
> ruling; `TODO.md` `#89`). What the license reaches is *use of the Works, their Outputs and
> results outside the Applicable Territory*, so the condition binds the serve, not the authoring.
> **Do not re-open this question without a new legal opinion.** Obligations that
> still bind: separate written authorization above 20M USD/yr (IV.1), prominent "MiniMax H3"
> display on any commercial UI (IV.2), NOTICE carriage (III.4), and no use of the Works or Outputs
> to improve another AI model (V.3). Governing law: Hong Kong. The Qwen3-VL-32B text encoder is
> Apache-2.0; the aggregate is not.

- **Model:** `MiniMaxAI/MiniMax-H3` (pinned `0919fb68…`) — joint video+stereo-audio diffusion model:
  33.1B DiT ×50 layers + a 33.4B Qwen3-VL-32B text encoder + f16t4d24 visual VAE + a 0.56 GiB audio
  VAE, served on one DGX Spark with SGLang 1.0's native diffusion pipeline.
- **Why the shipped set is pruned:** the full bf16 set is 134.1 GiB against ~109 GB of usable
  unified memory. This arm runs the AdaLN-pruned FP8 DiT (19.52 GiB) with an NVFP4-AWQ text encoder
  (14.61 GiB), the fp16 visual VAE and the fp32 audio VAE: 39.54 GiB / 42.5 GB resident, ~58 GB
  headroom. INT8 ConvRot is deliberately absent — GB10 is sm_121 and has no int8 scaled GEMM
  ("No implemented int8_scaled_mm for current compute capability"), so every INT8/W6A8/W4A8
  component in the Hub census is unavailable here, not untested.
- **Task:** `t2va` / `fl2va` — text or first/last frame → video + 32 kHz stereo audio, 4–15 s,
  768p, 24 fps. Single-request probe 2026-12-02 (not a measured cell): the request carries `task:"t2va"` and
  `target:{short_edge, aspect_ratio, duration_seconds}`; 1344x768/4 s/4 steps returned a
  `completed` MP4 (h264/yuv420p, 107 frames, 32 kHz stereo AAC) in 200 s at 46.6 GiB peak.
  The AdaLN question is settled: 1.0 reads the pruned curve table and rejects the AdaLN flags.
- **License:** MiniMax H3 Community License (territorial; non-US deployment only).

### The four-rank probe [`zz-minimax-h3-fl2va-t2va-tp4-sglang.yaml`](../../attic/media/zz-minimax-h3-fl2va-t2va-tp4-sglang.yaml) — measured negative (2026-10-24)

**Retired to [`attic/media/`](../../attic/media/ARMS-MANIFEST.md) 2026-11-19** — the negative below is
the arm's whole record; the engine-side wall is still open, so the arm buys nothing in the lane.

The QUESTIONS #7 four-rank cell ran on `.31`–`.34` (SGLang v0.5.22, `--num-gpus 4`,
`nnodes: 4, sp_degree: 4, ulysses_degree: 4` all rendered correctly). Three walls, in boot order:

1. **Arg parse** (`performance_mode: auto`): the auto-tuner probes torch device ids
   `0..num_gpus-1` as *local* (`auto_tune.py:840` → `AssertionError: Invalid device id`) — a
   1-GPU-per-node fleet cannot satisfy it. `speed` mode skips the auto-tuner; TP=4 resident is
   13.94 GiB/node, so `speed` fits trivially. **Fixed in-recipe.**
2. **Component staging**: repo-id-shaped `--component-weights-paths.*` overrides resolve via
   `HfApi().model_info`, which `HF_HUB_OFFLINE=1` kills before any cache fallback
   (`OfflineModeIsEnabled`, `weights/source.py:277`). Absolute pool paths short-circuit to the
   local branch. **Fixed in-recipe** (commit `b9ca89a`; all three Comfy files du-verified on the
   shared cache).
3. **The warmup + denoise wall — engine-side, unresolved.** With input saving *disabled* (the
   tp2-queue single-node fix) the engine's post-init warmup fails `FileNotFoundError` on the staged
   `warmup_image.png` on every rank and `/health` never flips past `workers_ready` — the four-rank
   serve needs input saving **enabled** at an absolute writable path (`/tmp/h3-inputs`, fixed
   in-recipe). With that fixed, the warmup request is accepted and then **the denoise loop
   deadlocks**: ~25 min frozen at `Warmup requests 0/1`, all four GPUs **0 % utilization**, zero
   errors in the serve log. The per-step activation exchange across ranks does not complete a
   single video request on this engine state; Torch SDPA is the auto-fallback attention backend on
   SM12.x and `nccl_port` is unset — the candidate axes for an upstream investigation.

Verdict: arg-plumbing and staging are solved and recorded in the recipe; the TP=4 video cell
cannot produce numbers on SGLang v0.5.22. Receipt:
`head:~/benchmarks/tp4-window-20261024/H3-TP4-CELL-RESULT.md` (the full four-boot chain).

**Re-confirmed under `--warmup-mode off` (window 3, 2026-10-25) and FILED upstream.** The retry
(`sparkrun_05929de845c64661_6517f5f8884b`, NCCL `DEBUG=INFO`, hand-set `NCCL_SOCKET_IFNAME` +
`NCCL_IB_HCA` + `NCCL_NVLS_ENABLE=0` — the same knob class that unblocked the GLM boot) booted
clean through all six components, `workers_ready`, Uvicorn bound, `/liveness` 200 — and `/health`
never reached 200 over 40+ min: the health gate's internal generation never returns. All four GPUs
0 % utilization, **zero errors** in all four serve logs. NCCL init is provably clean (`Connected
all rings/trees/binomial trees`, `Using network IB`) on every rank, so interface/transport
selection is excluded; `Defaulting to Torch SDPA backend on SM12.x` stands as the (supported)
attention path. Two independent boots, two different request issuers (engine warmup vs the health
gate), same silent freeze — the wedge is the engine's first cross-node pure-Ulysses collective.
**Filed as sgl-project/sglang#46390** (scrubbed; draft + receipt pointers in
`head:~/benchmarks/tp4-window3-20261024/` — `h3-retry-node{1..4}-serve.log`,
`h3-retry-launch.log`). The single-node proof on `.35` (window 2) is unaffected: the freeze needs
the cross-node exchange.

**Census confound (window 4, 2026-10-26):** the retry arm's serve binds **127.0.0.1 by default**
(`--host` unset → loopback), so in-container `/liveness` reads 200 while every outside probe —
including the fleet census's endpoint check — reads 000. Window-4's arm-1 relaunch hit exactly
this ("GPUs 0 % / health never binds" partially read as unbindable): the serve was up and
liveness-green inside the container while the outside world saw nothing. The window-3 freeze
finding stands (0 % GPU with warmup frozen past 40 min is a wedged engine, not a bind artifact),
but any future census of this arm must probe the bind first or pass `--host {host}` explicitly
(fix landed on the retry recipe, commit `640f937`). Evidence: arm-1 loopback serve logs
`head:~/benchmarks/tp4-window4-20261026/h3-arm1-loopback-node{0..3}-serve.log`.

## [humanizer-12b-q6k-llamacpp](humanizer-12b-q6k-llamacpp.yaml)

llama.cpp · **1 node (TP=1)** · **kept 2026-10-22** — the lane's text-rewriting arm.

The lane's **text-rewriting** arm, shipped on the owner's ask (2026-10-22): any draft in, the same
draft out in a human voice with every number, unit, date, name and quotation intact. It is
off-brief for the chat selection axes by construction (no reasoning, no tool calls), so it ships as
a *measured capability*, not as a selection candidate — and its bar was set before the run.

- **Model:** `jialinyyzz/humanizer-GGUF:humanizer-12b-Q6_K.gguf` (10,029,799,584 B) — the vendor's
  own Q6_K of a 12B `gemma4_unified` fine-tune of `google/gemma-4-12B`, Apache-2.0, ungated,
  262,144-token native window. **No chat template exists in the checkpoint** — the working surface
  is `/v1/completions` with the byte-exact prompt from the repo's `prompt_format.json`
  (`instr + "\n\n" + draft + sep`, fingerprint `cc51d66b4c593fbe`, asserted on every call), which is
  also why the archived vLLM bf16 arm's chat route 400'd. That was a property of the checkpoint,
  never an engine fault: vLLM says so verbatim ("you must provide a chat template if the tokenizer
  does not define one"), and this boot's `/v1/models` advertises no template either.
- **Boot (`.33`, `sparkrun_7b0a21d0dbeb323d_80fa71eb085e`):** TTR port-open **10.8 s** (engine init
  0.8 s, model load 10.0 s); `GET /v1/models` → `jialinyyzz/humanizer-GGUF`; 10,029,799,584 B pack.
  Engine `scitrera/dgx-spark-llama-cpp:b10549-cu131` — stock upstream llama.cpp carries
  `src/models/gemma4.cpp` at our `b2e5e9b` pin, so the arch needs no fork.
- **Speed:** `decode-triage` C1 **17.92 ± 0.04 t/s @ d0** (pp 999 t/s; five samples 17.87–17.96) and
  **17.87 ± 0.05 @ d8192** (pp 1,366 t/s). **2.36× the archived bf16 arm's 7.6 t/s**, at 10 GB
  instead of 88 GB of repo. The 40-rewrite harness independently read 55.1 s per 1k output tokens
  (18.1 t/s), matching the bench.
- **Quality — PASS at the pre-registered bar.** Same instrument, same 40 rewrites as the bf16 arm:
  **0 genuine fact errors vs the baseline's 1**. 69 heuristic flags, every one reviewed: numbers 8,
  dates 8, names 8, added numbers 45 — all the same value in another notation (`3,140`→`3140`,
  `2,840 EUR`→`2.840 EUR`, `4,100 USD`→`4.1k USD`, `September 25`→`9/25`), word→digit
  (`eleven`→`11`, `four years`→`4 years`), enumeration (`Step 1/2/3`) or a heading re-worded
  (`Little Cedar Group Opens Second…` → `Second Bristol Facility Launched by…`, company name
  intact). One compression worth knowing: the policy memo's "50 Mbps down and 10 Mbps up" becomes
  "50/10 (download/upload)" — both values survive, the unit is implied. No CJK output in 40
  rewrites; 42 formatting drops, all markdown markers.
- **Why Q6_K ships and Q4_K_M does not** (the same 20×2 instrument, one boot each, one variable):
  Q4_K_M (7.63 GB) is **29 % faster — 23.18 ± 0.19 t/s @ d0** — and loses **2 facts**: the
  tutorial's "about 90 minutes" became "A couple hours", and the trip report's year `2026` became
  `2006`. The falsifier was "no more genuine fact errors than the bf16 baseline (1/40)", so Q4_K_M
  is measured-rejected and Q6_K (10.03 GB) is the smallest tier that passes. Q8_0 (12.67 GB) and
  the `hoja-solutions` NVFP4 packs (8.25 GB, vLLM route) are unmeasured; the MLX packs and the
  CortiQ `.cmf` have no engine here.
- **Read honestly:** 0/40 vs 1/40 is not a quality *win* — the bar was "no worse than the
  baseline", and it met that. A one-event difference cannot rank two arms; the 29 % speed gap
  between Q6_K and Q4_K_M is far outside the 7–25 % inter-boot noise floor, which is why the
  quantization variable is the one that decided the ship. Sampling is per-request (temp 1.0,
  top_p 0.95, top_k off, min_p 0, rep 1.0, ≤2048 tokens); do not raise the temperature for longer
  drafts without re-running the instrument.
- **License:** Apache-2.0.
- **Receipts:** `head:~/benchmarks/humanizer-20261022-q6k/` (`boot.log`, `serve.log`,
  `models.json`, `decode-triage.{yaml,json,csv}`, `measure.json`, `analyze.log`, `probe-q6k.yaml`)
  and `head:~/benchmarks/humanizer-20261022/` for the Q4_K_M rejection; nodes `.33` and `.34`
  re-censused to 0 containers after each stop. Instrument: `tools/humanizer-measure.py` +
  `tools/humanizer-analyze.py`, guarded by `tests/test_humanizer_measure.py`.

## [zz-pyannote-community-1-diarization-cpu](../../attic/media/zz-pyannote-community-1-diarization-cpu.yaml)

**Retired to [`attic/media/`](../../attic/media/ARMS-MANIFEST.md) 2026-12-17** as the paired ranked conservation retirement for the Unlimited-SVG NVFP4 arm added in PR #532; the measurement below stays as provenance.

pyannote.audio on CPU + [`attic/media/mods/pyannote-diarize-server`](../../attic/media/mods/pyannote-diarize-server) ·
**1 node, CPU only** · **booted 2026-10-22** (task `4ee5df7e273859ab_64af2f7668b6`, HTTP-ready
9.56 s, stopped after measurement, 0 containers left).

- **Model:** `pyannote/speaker-diarization-community-1` (pinned `3533c8cf…`) — an 8.1M-param fp32
  speaker-diarization pipeline: a 5.9 MB powerset segmentation net over a 26.6 MB wespeaker ResNet34
  embedding net, plus VBx/PLDA clustering, all three bundled in one 33.7 MB repo.
- **Why it exists:** it is the instrument the drama-3 TTS arm lacks. It can report how many speakers
  a clip contains and whether speaker segments are self-consistent, and it cannot report whether any
  word was dropped. Served on 5 A725 cores at no GPU cost.
- **Route:** pyannote.audio + torch (aarch64 PyPI wheels) on CPU behind a stdlib HTTP server written
  by the lane mod — no engine here can serve it. `runtime: vllm` is only the launcher/distribution
  contract. Card DER 8.9 (REPERE) to 46.8 (Ego4D), no collar, overlaps scored.
- **Instrument:** measured by `tools/diarize-score.py` against `tools/diarize-fixture.py` (collar
  0.25, permutations mapped, DER>10% = falsifier), which scores who-spoke-when only: whether a TTS
  clip's words are intelligible still needs an ASR pass or the owner's ears.
- **Measured (2026-10-22, `.35`, 5 A725 cores, no GPU):** TTR port-open 9.540 s / HTTP-ready
  9.560 s from container start (`port_timeout_s: 1800` never bound); RTF **0.247** on an 11.4 s real
  two-voice dialogue and 0.62 on the 30 s synthetic file; **DER = JER 2.83 %** (collar 0.25, overlaps
  scored, speaker error 0) on `tier-b-two-voice.wav`; identical segments across repeat runs.
  Receipts: `.35:~/benchmarks-pyannote/`.
- **Tier A is adversarial by construction:** synthetic harmonic stacks are adversarial to
  embedding-based clustering — the arm reports **one speaker for a 2- and a 3-voice tonal file
  (DER 50.0 / 69.9 %, unchanged when the count is forced)**, while real speech scores DER/JER
  2.83 %. The failure is the fixture, not the arm; the tier-A bar must be evaluated on
  `tier-b-two-voice.wav`. Fixture hashes are not quoted in docs on purpose — the fixture manifest is
  the single source of truth and `tools/diarize-fixture.py --check` proves it, including that the
  files are real RIFF/WAVE containers (an earlier `--check` passed on headerless PCM).
- **Image:** boots only on an image carrying `libgomp1` (the aarch64 torchaudio wheel links
  `libgomp.so.1`; `python:*-slim` has no GCC OpenMP runtime) and the server must decode the WAV
  in-process, because torchaudio 2.8's only decode backend (torchcodec) dlopens `libnvrtc` and
  cannot load on a CPU-only image. `pyannote-cpu:4.0.7` on `.35` is that image
  (`~/pyannote-img/Dockerfile`), and the recipe documents both requirements next to the base digest.
- **License:** CC-BY-4.0, gated (auto-approve form), so preparing the snapshot needs an HF token
  with the conditions accepted on the launching host.

## [inworld-voice-isolator-gpu-script](inworld-voice-isolator-gpu-script.yaml)

`inworld-voice-isolation` (PyPI SDK) on the lane's CUDA base +
[`recipes/media/mods/voice-isolator-server`](mods/voice-isolator-server) ·
**1 node, GPU** · **booted 2026-11-22 (`.30`)** · **PIN-CVE-C PASS 2026-12-01 (`.32`)** — the
kokoro/phonon/pyannote shape (`runtime: vllm` as the launcher contract,
`readiness.inference: false`, `entrypoint: ""` because the base declares
`ENTRYPOINT ["vllm","serve"]`).

- **Model:** `inworld/voice-isolator` (pinned `9b0285b3…`, 489 MB) — Apache-2.0 48 kHz voice
  isolation as two checkpoints of one band-split dual-path net: 64.0M offline (`denoiser.safetensors`,
  8 s chunks overlapping by 2 s) and 58.2M causal realtime (`denoiser_realtime.safetensors`,
  look-ahead 0/2/4 frames, 63 ms algorithmic latency at 2). The safetensors carry their config as
  header metadata (`format: inworld-voice-isolation`, `num_params`, `sample_rate`, block plan); there
  is **no `config.json`** and no engine here registers the architecture.
- **Route:** the vendor SDK `inworld-voice-isolation==1.0.0` (pure-python wheel, `import
  inworld.voice_isolation`) behind a stdlib HTTP server written by the lane mod. Its `fast` extra
  (mamba-ssm, causal-conv1d) is a CUDA-only compile and is **not** used: the checkpoint's Mamba blocks
  are implemented in plain torch inside the wheel. `POST /v1/audio/isolate` takes a WAV (any rate,
  mono or multi-channel) and answers 48 kHz mono float32 WAV of the isolated voice; `?background=1`
  answers what was removed (input − voice); `GET /health` carries the model id, revision, device, mode
  and the last RTF; `GET /v1/models` names the served id.
- **Why GPU, and what the CPU route costs (measured 2026-11-20 on an x86 workstation, CPU, 5
  threads — a probe, not a GB10 cell):** on CPU the graph is far slower than realtime. A 2 s clip
  through the network took **20.3 s** (RTF ~10) and a 10 s clip through `isolate` **247.13 s**
  (RTF 24.7, the 8 s chunking plus the checkpoint's own second pass). One 200-frame forward profiles
  as `aten::addmm` 5.18 s over 177 calls and `aten::mm` 4.29 s over 48, with 3133 `mul`, 1490 `sum`
  and 42 `exp` calls around them — and one 800-frame `selective_scan` call is only 0.06 s, so no
  single kernel is the culprit: the graph is simply too expensive for these cores. The startup
  fixture needed 15.8 s for 1 s of audio on an idle host and 64.2 s on the same host under load, and
  a streaming-mode fixture had not finished after 60 s. That is why the arm is GPU-served and why the
  lane's CPU co-tenants are TTS and diarization, not this: a CPU serve here would be tens of seconds
  per clip. **Booted 2026-11-22 on `.30`** (boot `528419911f17a8a2_4abda6196abf`, port 8891;
  receipt `head:~/benchmarks/campaign-20261122/inworld-voice-isolator-first-boot/run.md`): `/health`
  ok, mode `offline`, device `cuda`, 48 kHz; `POST /v1/audio/isolate` on the tracked 1.0 s fixture
  returned HTTP 200, 192,080 B 48 kHz mono float32 WAV in 0.255 s, `requests 1 failed 0`,
  `last_rtf 0.2314`. Quality is **unscored** — no clean reference and no registry isolation-quality
  instrument exists, so the arm's gate is the fixture round-trip plus RTF (the card's VIBE board is
  distribution-scored), and the old 10 s-clip RTF falsifier was not separately measured.
- **Fixture:** [`mods/voice-isolator-server/fixture-noisy.wav`](mods/voice-isolator-server/fixture-noisy.wav)
  (96 KB, 1.0 s, 48 kHz mono PCM_16): a synthetic harmonic voice stack (F0 132 Hz with a slow glide,
  12 harmonics falling as 1/k, two syllable envelopes) under broadband noise + a 440 Hz tone + 50 Hz
  hum at 5 dB SNR, seeded so it is byte-stable. It is a *gate*, not a quality benchmark: the server
  isolates it once before the port binds and refuses to serve if the output length or finiteness is
  wrong. On the CPU probe it also dropped the fixture's noise-only gap by −43.3 dB (and the 10 s
  synthetic bench clip by −68.3 dB), which is a sanity signal, not a metric. `voice + background`
  reconstructs the input exactly (max error 0.0).
- **Boot receipt (2026-11-22, `.30`):** boot `528419911f17a8a2_4abda6196abf`, port 8891, `/health`
  ok, mode `offline`, device `cuda`, 48 kHz; `POST /v1/audio/isolate` on the tracked 1.0 s fixture
  returned HTTP 200, 192,080 B 48 kHz mono float32 WAV in 0.255 s, `requests 1 failed 0`,
  `last_rtf 0.2314`; receipt
  `head:~/benchmarks/campaign-20261122/inworld-voice-isolator-first-boot/run.md`.
- **PIN-CVE-C PASS (2026-12-01, `.32`):** the same argument fixture on the pinned base
  `vllm/vllm-openai:v0.33.0@sha256:d825baf9ce4b1b6bfc5ecc7b79880c7e6748c65a72d697ce3d47607aafa84c6e`
  returned a 192,080 B WAV; receipt `head:~/benchmarks/media-boot-20261202/` (in the inworld arm
  directory), corroborated by `recipes/PIN-CVE-C-VLLM-MAINTENANCE-20261206.md` row 2.
- **Quality-instrument gap:** quality is unscored — there is no clean reference and no registry
  isolation-quality instrument, so the arm's gate is fixture round-trip plus RTF (the card's VIBE
  board is distribution-scored); the old 10 s-clip RTF falsifier was not separately measured.

## [phonon-31m-tts-cpu](phonon-31m-tts-cpu.yaml)

`ptts` (PyPI, the vendor runtime) on `python:3.12-slim` +
[`recipes/media/mods/phonon-tts-server`](mods/phonon-tts-server) ·
**1 node, CPU only** · **authored and boot-verified 2026-10-25 (`.35`)** — the
kokoro-82m-tts-cpu shape (`runtime: vllm` as the launcher contract, `readiness.inference:
false`, kill shim, `distribution_config.models.enabled: false` because the server reads the
pool snapshot itself through the mod's real-file copy).

- **Contract:** `POST /v1/audio/speech` with `{"input": text, "seed": N}` (seed default 1234)
  answers 24 kHz mono 16-bit WAV; `GET /health` carries the model id + revision. The mod gates
  fail-closed: it stages the `ptts` venv (floor 0.4.1), a **real-file copy** of the checkpoint
  (a symlinked snapshot fails ptts' checkpoint check — measured), and the server at
  `/cache/runtime/phonon/`.
- **Boot receipt (`.35`, fixed recipe):** TTR **8.227 s** port-open / **8.257 s** HTTP-ready;
  c1 render **0.622 s wall for 4.56 s audio (RTF 0.136)**, repeat 0.641 (RTF 0.140); h01
  structured-data render 0.776 s / 7.52 s (**RTF 0.103**) — RTF consistent with the 2026-10-24
  probe (~0.17), byte-length identical to it.
- **Why this arm ships beside kokoro:** it **won the hard-sentence WER A/B** (literal WER
  **0.1747 vs kokoro 0.2329**, section above) — the two CPU TTS arms now split on measured
  strengths; clients choose per text class. Known limit (measured, both boots): **not
  byte-deterministic per invocation** — same seed/text, different PCM; score at the
  transcript/metric level. English only; Apache-2.0 (the 40m siblings are CC BY-NC).
- **Boot chain fixes recorded in the recipes' history:** the server accepts the
  runtime-appended `--served-model-name`; render uses the venv's `ptts` binary explicitly
  (`--ptts`); `--model-dir` feeds the render config; an explicit `command:` template consumes
  only placeholders, so every server flag is spelled in the template.
- **Receipt:** `head:~/benchmarks/tplt4-20261024/phonon-arm/` (`boot*.launch.log`,
  `RENDER-TIMINGS.txt`, `c1-boot5.wav`), stopped by literal task id, 0 containers after.

## [unlimited-svg-3.3b-nvfp4-image-to-svg-vllm](unlimited-svg-3.3b-nvfp4-image-to-svg-vllm.yaml)

`zaltahir/Unlimited-SVG-NVFP4` (pinned `d9ca53bd…`) · **MIT, ungated** · **1 node** ·
**authored 2026-12-16, NOT booted**.

- **Model:** the NVFP4 (`compressed-tensors` W4A16) quantization of `baidu/Unlimited-SVG` at
  upstream commit `b6398465…` (card `license: mit`, `base_model_relation: quantized`). Quantized
  FFN and routed-expert matrices cut the checkpoint from 6.21 GiB to 2.80 GiB (3.01 GB on disk),
  while the DeepEncoder (CLIP-L + SAM-ViT-B + projector), self-attention, shared experts, routers
  and `lm_head` stay native BF16. The measured BF16 arm
  (`unlimited-svg-3.3b-bf16-image-to-svg-vllm.yaml`) stays the quality-control control.
- **Engine — the card's serve line, lane-capped.** The model card's serve configuration is:
  `VLLM_USE_V2_MODEL_RUNNER=0 TRITON_ALLOW_NON_CONSTEXPR_GLOBALS=1 vllm serve ... --trust-remote-code
  --no-enable-prefix-caching --mm-processor-cache-gb 0 --limit-mm-per-prompt '{"image":1}'
  --max-model-len 32768 --max-num-seqs 1 --gpu-memory-utilization 0.85`, plus the upstream
  2048×2048 processor settings (`BASE_SIZE = 2048`, `IMAGE_SIZE = 2048`, `CROP_MODE = False` in
  `vllm/transformers_utils/processors/deepseek_ocr.py`). It names no explicit `--quantization`
  flags — vLLM auto-detects `compressed-tensors` / `nvfp4-pack-quantized` from `config.json`. Since
  GB10 has no native FP4/FP8 compute, the recipe pins `--moe-backend marlin --linear-backend marlin
  --attention-backend FLASHINFER` to the software fallback path. It keeps the pinned vLLM 0.33.0
  arm64 digest, reuses the `unlimited-svg-deepseek-ocr-patch` mod, lowers
  `--gpu-memory-utilization` to the lane's 0.75 (≤ 0.78 GB10 cap), and raises `--max-num-seqs` to
  the C10 floor of 10.
- **Not measured:** every cell — no boot, no task rate, no SVG artifact. The BF16 receipt
  (`18.54 s/img`, 0.0539 img/s) belongs to the control arm, not this one.

## [viggle-remake-h3-lora-v2v-comfyui-script](viggle-remake-h3-lora-v2v-comfyui-script.yaml)

**Authored 2026-11-16, never booted.** Viggle/Viggle-Remake is a character-swap and
instruction-edit **video-to-video** model shipped as a LoRA pair on MiniMax-H3, and the vendor's own
route is ComfyUI 0.42.0 plus a small custom node. This arm is that route as a sparkrun script arm:
the mod [`mods/viggle-remake-launcher`](mods/viggle-remake-launcher/) stages ComfyUI, the node pack
and the weights; `launcher.py` starts ComfyUI on a private port and serves `/health`, `/v1/models`
and `POST /generate`; the vendor's two API workflows ship verbatim in the mod.

**The graph is repointed, and that is the arm's one real decision.** The vendor's workflow loads
`minimax_h3_fl2va_bf16` (61.73 GiB) and `qwen3vl_32b_minimax_h3_bf16` (47.97 GiB) — ~110 GiB
resident before the VAE and the LoRA, against ~109 GB of usable unified memory on one GB10, and the
vendor's own install line downloads ~124 GB of base. So the mod stages the pair this lane already
measured in the H3 arm's design — the AdaLN-**pruned fp8** DiT (19.52 GiB) and the **NVFP4-AWQ** text
encoder (14.61 GiB) from `Comfy-Org/MiniMax-H3@e5eb578a`, plus the fp16 video VAE (4.85 GiB) and
fp32 audio VAE (0.56 GiB) — and the launcher rewrites exactly those two loader inputs. Nothing else
in the graph changes; the task picks the LoRA (3.51 GiB, one per run).

**Fit arithmetic.** 19.52 + 14.61 + 4.85 + 0.56 + 3.51 = **43.05 GiB** of weights, against ~109 GB
usable: ~60 GB of headroom for the sampler at 832x480x226 frames, which is the vendor's own example
shape. The `int8` siblings the card also carries (19.53 GiB each) are **not usable on GB10** — sm_121
has no int8 scaled GEMM, the same finding the H3 lane records — and the GGUF tiers (Q4_K_M 13.35,
Q6_K 16.38, Q8_0 20.72 GiB each of swap+edit) belong to a llama.cpp route this arm does not take.

**License: territorial, and the condition is the deployment location.** Viggle-Remake is a Model
Derivative distributed under the **MiniMax H3 Community License Agreement** — the same license the
two `zz-minimax-h3` arms ship under, including the exclusion of the EU, UK, Republic of Korea and the
USA. This lane's arms are deployed outside the United States by owner decision, which is what makes
the run inside the Applicable Territory; enforce the location. **Authoring this recipe is not a use
the exclusion reaches: the owner's 2026-11-22 ruling (relaying MiniMax's lawyers) settles that
recipe authoring and R&D about the model are allowed anywhere — do not re-open it without a new
legal opinion** (`TODO.md` `#89`). The
notice obligations (Agreement copy to third parties, NOTICE carriage, "Powered by Viggle Remake"
credit, no use of the Works to improve another model) are in the recipe banner.

**Two first-boot questions, both unmeasured and both named in the recipe:** whether the Remake LoRA
keys match the *pruned* DiT (`LoraLoaderBypassModelOnly` reports unmatched keys in the ComfyUI log —
the vendor repacked them against the base transformer), and whether ComfyUI 0.42.0 plus the node pack
starts under the pinned image. No cell is measured: no task rate, no Mem%, no receipt.

**The first attempt (2026-11-22, `.30`) died in staging, not in ComfyUI:** 81 s in, the node-pack
fetch answered `offline mode is enabled` because sparkrun exports `HF_HUB_OFFLINE=1` and the mod's
`hf download` inherited it. The mod now sets `HF_HUB_OFFLINE=0` for the detached stage process only
(the LTX arm's documented fix, `mods/ltx-25-launcher/run.sh:273`), so the launch itself stays
offline. Both questions above are still open.

Drive it from the launcher's own verb; `source` and `refs` must already be in
`/cache/runtime/viggle-remake/input` (the vendor's `examples/inputs/*` are not staged):

```bash
curl -s -XPOST localhost:8000/generate -H 'content-type: application/json' -d '{
  "task": "swap", "source": "swap-source.mp4",
  "refs": ["ref1.png", "ref2.png"], "seed": 0 }'
```

## [unlimited-svg-3.3b-mxfp4-image-to-svg-vllm](unlimited-svg-3.3b-mxfp4-image-to-svg-vllm.yaml)

vLLM 0.33.0 · **1 node (TP=1)** · **authored, NOT booted**.

- **Model:** [`IteraCompute/Unlimited-SVG-MXFP4`](https://huggingface.co/IteraCompute/Unlimited-SVG-MXFP4)
  (pinned `fa34fe78c487d6942a163c4dd22919ca7240447b`) — the 2.87 GiB OCP MXFP4
  (compressed-tensors w4a16) requantisation of `baidu/Unlimited-SVG@b639846504cd82058351bd2db65da17c4a848b6c`,
  MIT. It is one of the lane's two 4-bit image-to-SVG arms (the NVFP4 arm above
  is the other, with the BF16 arm as the quality-control control); the
  `--quantization` flag is omitted so vLLM reads the checkpoint's own
  compressed-tensors config.
- **Same launch surface as the BF16 arm:** `vllm/vllm-openai:v0.33.0` arm64
  digest `d825baf9…`, the lane-local `mods/unlimited-svg-deepseek-ocr-patch`
  processor patch, `VLLM_USE_V2_MODEL_RUNNER=0` /
  `TRITON_ALLOW_NON_CONSTEXPR_GLOBALS=1`, the 2048 × 2048 single-view patch,
  `gpu_memory_utilization 0.75`, `max_num_seqs 10`, `max_model_len 32768`,
  served id `Unlimited-SVG` on `/v1/chat/completions`.
- **Unverified:** vLLM 0.33.0 compressed-tensors MXFP4 on GB10/sm_121 has not
  been booted. Boot proof must show `/health` 200, `/v1/models`, weights loaded
  as MXFP4 (~2.87 GiB) without BF16 fallback, and one 2048 × 2048 image-to-SVG
  request with wall time and peak memory; if the engine refuses MXFP4 on
  sm_121, record the exact engine error instead of claiming a passing arm.

## [unlimited-svg-3.3b-bf16-image-to-svg-vllm (BF16 quality control)](unlimited-svg-3.3b-bf16-image-to-svg-vllm.yaml)

vLLM 0.33.0 · **1 node (TP=1)** · **booted 2026-12-08**.

- **Explicit BF16 quality control sibling** beside the lane's two 4-bit
  image-to-SVG arms, MXFP4 (`unlimited-svg-3.3b-mxfp4-image-to-svg-vllm`)
  and NVFP4 (`unlimited-svg-3.3b-nvfp4-image-to-svg-vllm`), per AGENTS.md
  §Recipes.
- **Model:** [`baidu/Unlimited-SVG`](https://huggingface.co/baidu/Unlimited-SVG)
  (pinned `b639846504cd82058351bd2db65da17c4a848b6c`), MIT, served as one
  2048 × 2048 global view with no tiling via the lane-local DeepSeek-OCR
  processor patch.
- **Measured 2026-12-08 on one DGX Spark (receipt `rcpt-e26637b82800`):**
  image-to-SVG route answered 1/1 task with a format-valid 1,196 B SVG in
  18.54 s (0.0539 img/s), TTR 146.5 s, OOM clean. Two earlier runs on the
  text-to-SVG route were format-rejected (SVG fragments with no `<svg>` root)
  and are unmeasured. Quality is format validity only; no fidelity score is
  recorded.

## Mods

All lane-local; each is referenced **unscoped** as `mods/<name>`, which sparkrun resolves adjacent
to the recipe (`core/mods.py` rule 2):

| mod | used by |
|---|---|
| [`ltx-25-launcher`](mods/ltx-25-launcher) | the LTX-2.5 recipe |
| [`viggle-remake-launcher`](mods/viggle-remake-launcher) | the Viggle-Remake v2v recipe (ComfyUI stage + the `/health`, `/v1/models`, `/generate` shim) |
| [`qwen-image-2.1-turbo-launcher`](mods/qwen-image-2.1-turbo-launcher) | the shipped Qwen-Image recipe and its 4-step probe |
| [`kromoss-launcher`](mods/kromoss-launcher) | the Kromoss image recipe and the MOSS-Image-SFT arm (diffusers custom-pipeline venv + the `/health`, `/v1/models`, `/generate` server) |
| [`audio8-tts-server`](mods/audio8-tts-server) | the Audio8 TTS recipe (transformers 4.57 venv + the `/health`, `/v1/models`, `/v1/audio/speech` server) |
| [`voice-isolator-server`](mods/voice-isolator-server) | the `inworld-voice-isolator-gpu-script` arm (SDK venv + the tracked fixture; RTF 0.2314, quality unscored) |
| [`vllm-omni-metrics-bridge`](mods/vllm-omni-metrics-bridge) | the Qwen-Image vLLM-OMNI recipe (the wrapper its `command:` runs through) |
| [`unlimited-svg-deepseek-ocr-patch`](mods/unlimited-svg-deepseek-ocr-patch) | the Unlimited-SVG BF16, MXFP4 and NVFP4 recipes (rewrites vLLM's DeepSeek-OCR image processor to one 2048×2048 global view before launch) |

## Declined updates

### Update finding `5e1d7a1cbd1b` — `YannickGaspar/PaddleOCR-VL-1.8-FLARE` (declined 2026-12-21)

The `D:newer-quantisation` finding proposes swapping the pinned model on
`paddleocr-vl-1.8-0.9b-bf16-ocr-vllm.yaml` for `YannickGaspar/PaddleOCR-VL-1.8-FLARE`. It is
**not adopted** — the candidate is a HyperFlare/FLARE `flare-core` export for DGX Spark GB10,
not a standard Transformers/vLLM checkpoint:

| item | evidence |
|---|---|
| runtime / checkpoint format | `config.json` declares `{"flare":{"format":"flare-core","served_model_name":"PaddleOCR-VL-1.8","serving_context":8192,"platform":"gb10"}}`; default branch `main` (sha `d31b40f3fc0dedcdb07a489145f7f80935a78623`) carries only `config.json`/`README`/`LICENSE`/`publisher.json` with no weights, while branch `gb10` (sha `b013a4c419f04d605fa9418b700a6df2583fd52b`) holds `weights/layer-000..017.safetensors` + `weights/misc.safetensors` and `deployments/gb10-tp1/rank-0/{graphs,kernels,initial-state}.safetensors`. It is served by the HyperFlare `flare run` runtime (build `21b6e4b6` + PRs #1297/#1298, FlashInfer #643), ships signed executable GPU kernels and captured graphs from a brand-new 0-download publisher (created 2026-12-21T19:16:25Z), and stock `vllm/vllm-openai:v0.33.0` cannot load it. |
| missing files | no `tokenizer.json`, `tokenizer_config.json`, `processor_config.json`, `preprocessor_config.json`, `modeling_paddleocr_vl.py`, `configuration_paddleocr_vl.py` or `chat_template`, so `--trust-remote-code` cannot bridge the gap. |
| base revision | it is an export of `PaddlePaddle/PaddleOCR-VL-1.8@7ce6ff8e4aac449e61f6086641912161b09216ae`, not the recipe's boot-verified pin `PaddlePaddle/PaddleOCR-VL-1.8@ca6cbfe01cd8f7a226fdc4d0fcfed35f81695e0f` (receipt `rcpt-97e0b88bfea0`). |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed weights-branch sha `b013a4c419f04d605fa9418b700a6df2583fd52b` is recorded on the tombstone only. |
| license | Apache-2.0 — recorded, not a blocker. |

`recipes/media/paddleocr-vl-1.8-0.9b-bf16-ocr-vllm.yaml` is unchanged and still pins
`PaddlePaddle/PaddleOCR-VL-1.8@ca6cbfe01cd8f7a226fdc4d0fcfed35f81695e0f` with container
`vllm/vllm-openai:v0.33.0@sha256:d825baf9ce4b1b6bfc5ecc7b79880c7e6748c65a72d697ce3d47607aafa84c6e`.
An archival tombstone at
[`attic/media/zz-declined-yannickgaspar-paddleocr-vl-1.8-flare.yaml`](../../attic/media/zz-declined-yannickgaspar-paddleocr-vl-1.8-flare.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

## Attic index

Retired media arms live in [`attic/media/`](../../attic/media/) with their manifest ([`ARMS-MANIFEST.md`](../../attic/media/ARMS-MANIFEST.md)):

| file | what it holds |
|---|---|
| [`zz-minimax-h3-fl2va-t2va-tp4-sglang.yaml`](../../attic/media/zz-minimax-h3-fl2va-t2va-tp4-sglang.yaml) | Retired 2026-11-19 — the four-rank TP=4 video probe; measured negative (deadlock in the first distributed video request) |
| [`zz-pyannote-community-1-diarization-cpu.yaml`](../../attic/media/zz-pyannote-community-1-diarization-cpu.yaml) | Retired 2026-12-17 — CPU speaker-diarization instrument; ranked conservation retirement |
| [`zz-qwen-image-2.1-turbo-4step-diffusers-script.yaml`](../../attic/media/zz-qwen-image-2.1-turbo-4step-diffusers-script.yaml) | Retired 2026-12-22 — probe of the shipped Qwen-Image arm's native `sigmas` path; 4-step cell 6.365 s, duplicate/no-longer-relevant |
| [`zz-minimax-h3-fl2va-t2va-sglang.yaml`](../../attic/media/zz-minimax-h3-fl2va-t2va-sglang.yaml) | Retired 2026-12-22 — MiniMax-H3 T2VA single-node probe; the 2026-12-02 boot is an uninstrumented single-request probe, not a serving benchmark, and no quality instrument exists; factory receipt `rcpt-0ea66c6082d1` was `preflight_failed` (BeeGFS snapshot absent on node-30; serve never launched); territorial license, non-US deployment only |

## Lane notes

The bring-up notes written while these arms lived in Explore stay in that archive, frozen:

| file | what it holds |
|---|---|
| [`attic/explore/QWEN-IMAGE.md`](../../attic/explore/QWEN-IMAGE.md) | Qwen-Image-2.1-Turbo bring-up: license banner, engine/venv design, the §6 acceptance table, the two mod defects, and the faster vLLM-OMNI route (measured 2026-10-21; its separate arm booted 2026-10-22). |
| [`attic/explore/LTX-25.md`](../../attic/explore/LTX-25.md) | LTX-2.5 bring-up: access/prerequisite, the pinned ComfyUI unit, weights, the two-stage measurement table, the traps re-learned. |
| [`attic/explore/EXPLORE-MODELS-RESEARCH.md`](../../attic/explore/EXPLORE-MODELS-RESEARCH.md) §6–§7 | The media-gen and humanizer research passes that produced these arms. |
| [`attic/explore/AGENTS.md`](../../attic/explore/AGENTS.md) | Per-arm measured histories and serving traps, including drama-3 and the media-gen arms. |

The humanizer bf16 sibling and the media-gen probes that never shipped remain archived under
[`attic/explore/`](../../attic/explore/) — the archive is frozen provenance, so a retired arm is
not resurrected into this lane.

### Pyannote arm (2026-10-22)

- **A `--check` that compares sha256 proves byte-stability, not shape.** The fixture builder wrote raw
  PCM frames under a `.wav` name, so `--check` and the determinism cells both passed on files no
  decoder could open; the arm then answered `400 file does not start with RIFF id`. `--check` now
  decodes every fixture as well as comparing bytes, and a guard goes red on headerless PCM.
- **Push history, for anyone reading a reflog:** commit `92b7931` quoted the tier-A *reference speech
  seconds* (20.0 / 24.0) as DER; the real values are 50.0 % / 69.9 %. It was replaced by `811f67f`
  with a `--force-with-lease` over my own commit — the one sanctioned force-push case here. `92b7931`
  may survive in another clone's reflog carrying the wrong numbers; `811f67f` is the record.


---

## Footnotes from root README

_These footnotes were moved here from the root [README.md](../../README.md) to keep the main index concise. They document arm-specific measurement provenance._

* _The **Viggle-Remake** row is an **authored arm, not a booted one** (2026-11-16): recipe, ComfyUI stage mod, launcher shim and the vendor's two API workflows exist and `sparkrun recipe validate` prints one deliberate `restated-managed-path` suggestion, but no cell is measured — task rate and Mem% are `—`. 46.2GB is what the mod stages: the AdaLN-pruned fp8 DiT 19.52 GiB + NVFP4-AWQ text encoder 14.61 GiB + fp16 video VAE 4.85 GiB + fp32 audio VAE 0.56 GiB from `Comfy-Org/MiniMax-H3@e5eb578a` plus one 3.51 GiB LoRA repack = 43.05 GiB, against the vendor's documented bf16 pair (61.73 + 47.97 GiB) that cannot fit one GB10. Two first-boot questions are named in the recipe, not answered: whether the Remake LoRA keys match the pruned DiT, and whether ComfyUI 0.42.0 plus the node pack starts under the pinned image. Lane section [`recipes/media/README.md`](recipes/media/README.md#viggle-remake-h3-lora-v2v-comfyui-script)._
* _The **LTX-2.5** row is its first boot (2026-10-21, `.35`, clock-capped at 2200 MHz): 1344×768 / 121 frames / 24 fps warm **78.1 s/clip** (cold, model load in, 100.13 s), peak **84.0 GiB** of 121 = the `69%` cell. Output ffprobe: h264 1344×768, 121 frames, 24 fps, 5.0417 s + AAC stereo 5.010 s. The repo is `gated: auto` — the mod fails closed without a per-node `HF_TOKEN`, and the license is `ltx-2.x-community-license-agreement` (free below a $10M-revenue Commercial Entity). Receipt `~/benchmarks/ltx25-recipe-20261021/`; lane section [`recipes/media/README.md`](recipes/media/README.md#ltx-25-22b-nvfp4-t2v-comfyui-script)._
* _The **Kokoro** row: no accuracy score (the instrument has no TTS pass) and no ladder (single-request server). 0.31GB is the ONNX weight set — the process costs **1.55 GiB** measured RSS, which is what a co-location budget counts. Boot-verified 2026-10-19 on `.34`: HTTP-ready 14.4 s, RTF 0.588-0.601 on the A725 set; `recipes/media/README.md` §kokoro-82m-tts-cpu._
* _The **humanizer-12b** row is the lane's only non-chat arm (`✍️` text rewriting, off-brief for the four axes): no C2/C5/C10 (single-request rewriter) and no accuracy battery — its quality cell is a **rewrite-fidelity** score instead, 0 genuine fact errors across the archived bf16 arm's own 40-rewrite instrument vs that baseline's 1. C1 17.92 ± 0.04 @ d0 pp999 tg128, n=5 decode rows, `--skip-run` on the boot (`bench_5575691dd5bc`); the 7.63 GB Q4_K_M tier is 3.05× faster (23.18) and **measured-rejected** (2 fact errors). Receipts `~/benchmarks/humanizer-20261022-q6k/`; lane section [`recipes/media/README.md`](recipes/media/README.md#humanizer-12b-q6k-llamacpp)._
* _The **Kromoss** row is a MOSS-Image text-to-image fine-tune served by the diffusers custom `MOSSImagePipeline`: control 1024² 50-step CFG-3 **143.884 s/img** (2.88 s/step, peak alloc 28.19 GiB) and the 8-step dmd2 LoRA fast cell **18.341 s** (2.29 s/step, 26.44 GiB) — the step knob is proven live, pass `-o lora=<snapshot>/8-steps-dmd2-lora.safetensors`. Apache-2.0. Receipt `head:~/benchmarks/tp4-lane-20261024/kromoss/`; lane section [`recipes/media/README.md`](recipes/media/README.md#kromoss-mossimage-5b-bf16-diffusers-script)._
* _The **MOSS-Image-SFT** row is an **authored arm, not a booted one** (2026-11-22): the vendor's own 5.08B-param MOSS-Image checkpoint (base `OpenMOSS-Team/MOSS-Image-Base`) on the same diffusers custom `MOSSImagePipeline`, served by the lane's kromoss launcher, whose venv already clears the card's floors. 27.2GB is the repo's weights (transformer 10.16 + text encoder 16.79 + VAE 0.25) and ~30–36 GiB peak is expected, not measured; the card's control is 50 steps at CFG 3 with `uncond_skip_layers=[22]` (~100 DiT forwards/image), so no rate cell exists. Apache-2.0, no banner. Lane section [`recipes/media/README.md`](recipes/media/README.md#moss-image-sft-5b-bf16-diffusers-script)._
* _The **Audio8** row is an **authored arm, not a booted one** (2026-11-22): a 0.6B DualAR TTS with a bundled 44.1 kHz codec, served by the repo's own custom Transformers code under a staged venv — the card's ceiling is `transformers<5`, so it cannot ride the sibling diffusers arms' 5.x venv. 2.39GB is `model.safetensors` 1.20 + `codec.pth` 1.35. Apache-2.0 and ungated, so no `📜`; `🤏` is the 0.6B body. The lane's TTS contract is `POST /v1/audio/speech`, and no RTF, wav round-trip or WER is measured. Lane section [`recipes/media/README.md`](recipes/media/README.md#audio8-realistic-air-06b-bf16-transformers-tts)._
* _The **Idol** row is an **authored arm, not a booted one** (2026-11-08): the recipe, the SDK-staging mod and the one-shot trial shape exist and `sparkrun recipe validate` clean, but no number in the row is measured — the task-rate and Mem% cells are `—` and `3.08GB` is the repo's five weight files (the two gated encoders add **3.70 GB** on disk: DINOv3 `model.safetensors` 3.36 GB + FLUX.2 `vae/` 336 MB). The card's **7.2 GB peak** and every benchmark cell are its own 1 × H100 measurements — no GB10 row exists. **Not booted for two external reasons:** the two gated encoders are not staged — read on the head 2026-11-08, each pool repo holds only `refs/main` and no `snapshots/` directory, which matches the account probe (`/raw/main/config.json` answers **403** for both) — and the fleet window belongs to the campaign. The idol weights themselves are staged and byte-complete (snapshot `2731c2291f…`, 3.08 GB). The arm is runnable once a node is free: TP=1 by construction. Lane section [`recipes/media/README.md`](recipes/media/README.md#idol-18b-bf16-3dgs-script)._
* _The **Qwen-Image vLLM-OMNI** row is the Diffusers row's checkpoint (`fc13ba19…`, CFG=1, 8-step) on the engine that ships its own `QwenImage21Pipeline`: **8.610–8.704 s warm** at 1024² against the Diffusers route's 11.3–11.4 s (11.0 s first request of a boot), 10/10 PNGs byte-identical, TTR 251 s cold / 209 s warm — but the step knob is inert there (4/8/12 steps identical) and the OMNI route misses the two-ink prompt (6 hue families where the Diffusers arm renders two). Receipt `~/benchmarks/omni-qwen-image-20261022/`; lane section [`recipes/media/README.md`](recipes/media/README.md#qwen-image-21-turbo-7b-bf16-vllm-omni)._
* _Not indexed yet: the `zz-minimax-h3` T2VA and `zz-qwen-image-…-4step` probes are retired in `attic/media/`. No row is given to an arm with no receipt unless the row carries no measured cell and says why (the Idol row above is that case: authored and registered, not booted)._

**Measured 2026-12-08 on one DGX Spark (receipt `rcpt-e26637b82800`):** the image-to-SVG route with the DeepSeek-OCR patch answered 1/1 task with a format-valid 1,196 B SVG in 18.54 s (0.0539 img/s), TTR 146.5 s, OOM clean. Two earlier runs on the text-to-SVG route were format-rejected (SVG fragments with no `<svg>` root) and are unmeasured. Quality is format validity only; no fidelity score against the source image has been recorded.

Measured 2026-12-08 (model revision `ca6cbfe0`) on one DGX Spark (receipt `rcpt-97e0b88bfea0`): healthy boot, clean OOM, TTR 139.7 s; the `ocr_chat` surface answered 1/1 task at 5.29 req/s (0.19 s, 733 B, format-valid) on `/v1/chat/completions`, with no engine-reported peak memory. Two earlier same-day healthy boots were unmeasured — the generic media probe found no `/generate`, `/v1/audio/speech`, or `/v1/images/generations` route and its chat-vision request returned an empty assistant message; the arm answered only through the `ocr_chat` surface. The lane has no OCR accuracy instrument, so quality is unmeasured and the rate is a one-task probe, not an accuracy claim.
