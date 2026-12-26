# DeepSeek V4.1-Flash on DGX Spark — `ds4`

DeepSeek-V4.1-Flash served on NVIDIA DGX Spark (GB10) nodes with SGLang, plus one
llama.cpp arm (the ISTA-DASLab GSQ-RCO Coder GGUF). Two shipped recipes, one per
SGLang engine; both serve the model's full 1M-token window, and the llama.cpp arm is
single-node by construction (see its own section for what it does and does not hold
resident).
The retired EXL3/vLLM lane and all lane history — measurements, boot receipts,
negative results, working notes — live under [`attic/ds4/`](../../attic/ds4/)
(see the [Attic index](#attic-index)).

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [deepseek-v4.1-flash-knapcio-tp4-1m-sglang](#deepseek-v41-flash-knapcio-tp4-1m-sglang)
  - [Measured: aff52fa5 parity A/B/C (2026-10-26 evening, quartet .31–.34)](#measured-aff52fa5-parity-abc-2026-10-26-evening-quartet-3134)
  - [Measured: TP=4 ladder and suite](#measured-tp4-ladder-and-suite)
  - [Measured: the v2.4 serve line](#measured-the-v24-serve-line)
  - [Measured: 2026-10-22 live baseline boot (online, scheduler-placed)](#measured-2026-10-22-live-baseline-boot-online-scheduler-placed)
  - [Measured: the aff52fa5 overlay survey arms (2026-10-26 window 4)](#measured-the-aff52fa5-overlay-survey-arms-2026-10-26-window-4)
  - [What it serves](#what-it-serves)
  - [Run it](#run-it)
  - [Requirements](#requirements)
  - [Knobs a user cannot infer](#knobs-a-user-cannot-infer)
  - [A healthy boot](#a-healthy-boot)
  - [License](#license)
  - [Launch caveats](#launch-caveats)
- [deepseek-v4.1-flash-1214-flare-tp4-1m-weightless (shipped production arm)](#deepseek-v41-flash-1214-flare-tp4-1m-weightless-shipped-production-arm)
  - [Install the flare-glp runtime plugin](FLARE-GLP-PLUGIN-INSTALL.md)
  - [Engram row-cache profile and impact](FLARE-ENGRAM-CACHE-PROFILE.md)
  - [Hyperflare-GLP stack](LITTLECEDAR-HYPERFLARE-GLP.md)
- [The vendored adapter set](#the-vendored-adapter-set)
- [deepseek-v4.1-flash-tensorfold-tp2-1m-sglang](#deepseek-v41-flash-tensorfold-tp2-1m-sglang)
  - [Rebuild](#rebuild)
  - [What it serves](#what-it-serves-1)
  - [Run it](#run-it-1)
  - [Knobs a user cannot infer](#knobs-a-user-cannot-infer-1)
  - [License](#license-1)
  - [Launch caveats](#launch-caveats-1)
- [deepseek-v4.1-flash-1017-gsq-rco-coder-gguf-llamacpp](#deepseek-v41-flash-1017-gsq-rco-coder-gguf-llamacpp)
- [SM121 survey arms (zz-, DeepGEMM gate cleared 2026-11-07)](#sm121-survey-arms-zz--deepgemm-gate-cleared-2026-11-07)
- [zz-deepseek-v4.1-flash-1017-picom-tp4-1m (booted 2026-11-17)](#zz-deepseek-v41-flash-1017-picom-tp4-1m-booted-2026-11-17)
  - [What the engine brings](#what-the-engine-brings)
  - [Measured: depth-0 ladder and standard suite (2026-11-17)](#measured-depth-0-ladder-and-standard-suite-2026-11-17)
  - [Upstream PRs integrated](#upstream-prs-integrated)
  - [Run it](#run-it-2)
  - [Fabric contract (why NEXT_DEV* == PREV_DEV*)](#fabric-contract-why-next_dev--prev_dev)
  - [Open boot gates](#open-boot-gates)
  - [Production arms (2026-11-18)](#production-arms-2026-11-18)
  - [Probe arms: prefill chunk budget, Engram read batch, output ceiling (authored 2026-11-17; all three booted in the 2026-11-18 production window)](#probe-arms-prefill-chunk-budget-engram-read-batch-output-ceiling-authored-2026-11-17-all-three-booted-in-the-2026-11-18-production-window)
  - [License](#license-2)
- [zz-deepseek-v4.1-flash-1017-weightless-tp4-1m (authored 2026-11-20, never booted)](#zz-deepseek-v41-flash-1017-weightless-tp4-1m-authored-2026-11-20-never-booted)
- [zz-deepseek-v4.1-flash-1017-nvfp4-tp4-1m-vllm (retired 2026-12-08: NVFP4 expert loader mismatch)](#zz-deepseek-v41-flash-1017-nvfp4-tp4-1m-vllm-retired-2026-12-08-nvfp4-expert-loader-mismatch)
- [deepseek-v4.1-flash-1017-aneda-tp4-1m (shipped production arm)](#deepseek-v41-flash-1017-aneda-tp4-1m-shipped-production-arm)
  - [Aneda, Weightless and the Picom ds41f runtime](ANEDA-WEIGHTLESS-PICOM.md)
  - [Install the Aneda runtime plugin](ANEDA-PLUGIN-INSTALL.md)
  - [Install the flare-glp runtime plugin](FLARE-GLP-PLUGIN-INSTALL.md)
- [picom vs knapcio: one model, two engines on four GB10s](#picom-vs-knapcio-one-model-two-engines-on-four-gb10s)
- [External stack: spark-ds41f (survey, 2026-11-08)](#external-stack-spark-ds41f-survey-2026-11-08)
- [Upgrade candidates (measured elsewhere, not queued)](#upgrade-candidates-measured-elsewhere-not-queued)
- [Declined updates](#declined-updates)
- [Quality benchmarks](#quality-benchmarks)
- [Attic index](#attic-index)

## deepseek-v4.1-flash-knapcio-tp4-1m-sglang

| | |
|:--|:--|
| Recipe | `recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml` |
| Engine | SGLang (`sglang.launch_server`), driven through the mod shim `recipes/ds4/mods/dsv41-sglang-overlay` |
| Model | [`deepseek-ai/DeepSeek-V4.1-Flash-1017`](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017) (native MXFP4/F8, official weights, 2026-10-17 refresh) |
| Pin | `model_revision: 08c8657f…` (the 2026-11-10 template refresh, validated end to end on `.31`-`.34`) — its only delta over the 2026-10-17 refresh (`1bae0e10…`) is the upstream `chat_template.jinja` (16,722 B; all 48 shards byte-identical); the image's baked `fb2764a5…` is the superseded base and is never served |
| Size / fit | 510 GB, `mem_fraction_static` 0.78, `chunked_prefill_size` 16384 (2026-10-24 cell; upstream production runs 8192 — see the deviations table below) |
| Topology | TP=4, EP=1 — four GB10 nodes, one rank per node |
| Context | 1,048,576 tokens served |
| Spec decode | DSpark k=5, verify-all |
| Transport | RoCEnante RDMA (shipped on) |
| Image | `ghcr.io/littlecedar/littlecedar-sglang:dsv41-canary-roce-aff52fa5@sha256:7c3cb3947005…` — **production overlay since 2026-10-26 (adoption)**: vendored from upstream knapcio `aff52fa5` (v2.5+, 79 commits past the v2.4 pin; quarantined v2.4 lineage retired, carries the SGLang #41303 SWA-safety backport and ~26 zero-fuzz dsv41 backports on the same `f80c91a4b` tree) with the local health-port patch, base digest-pinned (`Dockerfile.knapcio-dsv41-aff52fa5`; full in-image gate green). Healthcheck note: a first same-tag build `21d1bf34…` shipped the unpatched boot.py (its healthcheck probes 8888 and reads unhealthy while serving — patch only implements the health branch, serving unaffected); the corrected `3f4480818acb…` is the shipped image and recipe `container:` target. The v2.4 line it replaces: `canary-roce@sha256:acfc331a…` (rebuilt 2026-10-22 digest-pinned as `canary-roce-20261022` `sha256:0cbe228a…`, drop-in — `~/benchmarks/ds4-expin-20261022/image-compare.txt`) — vendored header kept at `Dockerfile.knapcio-dsv41` for provenance. |
| Tags | `official`, `fast`, `large_context`, `lcg_favorite`, `vision` |
| Measured | **TP=4 ladder, first C2/C5/C10 row for this lane (2026-10-18)** — C1 **67.18 ± 6.97** (pooled n=25, CV 10.4 %) / C2 89.9 / C5 113.4 / C10 115.4 t/s, two **v2.3-serve-line** boots, 5 runs/cell (`benchmarking/concurrency-ladder.yaml`; `~/benchmarks/tp4-20261018/`, see [Measured](#measured-tp4-ladder-and-suite)); the shipped v2.4 line's own takes — interleave flag off — are in [the v2.4 section](#measured-the-v24-serve-line). Depth-0 C4/C8/C16 118.9 / 107.5 / 115.9 (3 runs/cell, `benchmarking/ds4-sglang-depth0-ladder.yaml`, `--fresh`) at parity with the V4.1 base inside the two arms' spreads; KV pool 9,277,952 (the 9.4M pin clamps), prefill 119k 29.5 s / 231k 64.8 s (`~/benchmarks/ds4-knapcio-1017-20261018/arm-1017/`). The earlier single-boot **81.0** is one draw from that C1 pool (2.0 σ above its mean), not an attributable gain |
| Boot-verified | 2026-10-18, warm relaunch **545.9 s** (weight load 300.6 s + DSpark draft 66.8 s, packed Engram on all four ranks), `/v1/models` = the 1017 id, chat answers, vision **3/3** + text control (`~/benchmarks/ds4-knapcio-1017-20261018/`). Standard suite on a later boot, one serve: house **36/37**, needle **3/3 at 32k / 131k / 983k**, tool-eval-bench **90** (`~/benchmarks/tp4-20261018/knapcio-suite/`) |

**Adoption boot (2026-10-26, quartet `c989632ede4f538e_06d0703ef003`, canary-roce-aff52fa5):**
ladder C1 **64.08 ± 3.66 agg** (bar ≥ 64.0 — clears by **+0.08, i.e. at the edge of the bar's
noise band**) / C10 **152.24 ± 13.88 agg**, peak **202.8 t/s**; house **36/37**
(hard items 17/18); needles 32,768 **10/10** and 131,072 **10/10**; the 983,040 rung was still
in flight at ship time (started 23:31Z, 7,200 s wrapper — not a ship gate). Receipts
`~/benchmarks/tp4-window4-20261026/` on the head. Every landed bar cleared its threshold on the
first boot — adoption confirmed: **matches the shipped bars, C1 at the bar's edge** (no headroom
claimed; the flag-track arms must keep the same-window paired comparison to read any C1 delta).

The 983,040 rung landed after the ship (00:07Z, wrapper in full): **10/10 PASS**, top rung
980,835 prompt tokens, finish `stop` on every item, 289.7 s at depth 10 — the full needle bar
3/3 on the new overlay closes clean (`trial-needle-983040.json`).

**Known failure — cold ~1M requests wedge this engine (2 of 4 measured, 2026-11-19).** On the
shipped serve a request whose cold prefill is ~1,000,000 tokens can hang on its first decode step
inside a TP collective: the prefill completes and is logged, the detokenizer heartbeat stops, the GPU
sits at ~96 % utilisation and ~17.9 W (a spin, not compute) and the request never returns; 600 s
later the server's own `ProcessGroupNCCL` watchdog aborts the collective. Both reproductions are in
`head:~/benchmarks/lc-vision-20261119/knapcio/` — `wedge-nccl.txt` is a cold 512-token generation
(`OpType=_ALLGATHER_BASE`, `SeqNum=14471`) and `wedge2-nccl.txt` is a cold **32-token retrieval**
(`OpType=ALLREDUCE`, `SeqNum=25870`), so it is not generation-specific. It is intermittent: two other
cold ~1M requests on the same image completed (105.6 tok/s after a 404 s prefill). The pool is not
the cause — `max_total_num_tokens` is 5,755,136 and a 1.01M-token request is 17.6 % of it. Operationally:
treat any ~1M request as restart-risky (send it with a smaller `--context-length` window if the answer
allows, or expect to restart the serve), and read
[`PICOM-VS-KNAPCIO.md`](PICOM-VS-KNAPCIO.md) §"Long-context decode" before choosing this arm for
million-token work — picom answered 3 of 3 cold ~1M requests in the same window.

The c3 candidate line (the #43401 candidate-block indexer-scoring re-port, survey arm 3) **did not
ship** — terminal arch gate: DeepGEMM's paged-sparse logits family is SM100-only at csrc and GB10
is SM121 (`DEEPSEEK.md` §19.1); the shipped line above is unchanged.

**Protocol comparability (upstream `aff52fa5`).** Upstream publishes two decode protocols whose c1
figures are not interchangeable: sparkDash 1.8.8 prose c1 **91.3** (one prose prompt, 256 new tokens,
temp 0, thinking off, median of 3 after two discarded warm-up runs) and speedbench 0.3 prose c1
**64.7** (speedbench 0.3: 73 frozen prompts in six categories, c1, 256 tokens — 64.7 is the
**prose category** geomean; the full-mode geomean over all 73 prompts is **87.5**). Our ladder C1
**64.08 ± 3.66** (depth 0, pp 2048, tg 128, five runs, first run cold-contaminated at 19–39 t/s,
§"Measured: the v2.4 serve line" (d)) matches neither: 91.3 differs in prompt, length and warm rule;
64.7 differs in prompt set. Upstream's own two protocols **agreed** at v2.5 `c3fe50a8` (88.6 vs 85.9)
and **diverge** at aff52fa5, so protocol explains part of any gap and a config deficit may remain —
size both with the paired arms under [Run it](#run-it). Upstream also caps clocks at 2200 MHz; this
fleet locks 2236 (~1.6 % in our favour, not emulated).

**Adopted from the aff52fa5 production block (2026-10-26).** Defaults now ON in the launcher, each
`AB_ENV`-overridable and disablable with `-o env.KEY=0` (flags accept `off` to omit the flag
entirely): `DSV41_CERT_HEAD=1` + `DSV41_CERT_HEAD_M=6,12,18,24,30,36,42,48`,
`DSV41_FAST_LOAD_EP_SIZE=1`, `DSV41_FAST_LOAD_N_EXPERTS=384`, `WATCHDOG_TIMEOUT=1800`,
`SLEEP_ON_IDLE=1` (`--sleep-on-idle`), `ENABLE_DEEPSEEK_V4_FP4_INDEXER=1` (README: no effect on
V4.1, kept for argument-line identity). `DSV41_ENGRAM_KEEPALIVE_MS` needs no env — the compiled
default is 25 ms (`adapter/row_store.cpp:288`). Two production knobs ship **unset** by owner
decision: `DSV41_PREFILL_BYPASS` (upstream's own `.env` calls it experimental) and
`MIN_FREE_SLOTS_DELAY` (S3 A/B below measured it negative on the pre-adoption line) — both arm-only
until a same-window win.

**Shipped-line deviations from upstream's production block** (the strict-parity arm below restores
all four):

| knob | upstream production | shipped | why |
|---|---|---|---|
| `CHUNKED_PREFILL_SIZE` | 8192 | 16384 | 2026-10-24 #2 cell: 2.35× the 1M cold prefill (245.0 s vs ~576 s mean), needle 5/5 at ~999k |
| `PREFILL_DECODE_INTERVAL` | 2 | 0 | 17–28 % ladder cost at 2 (measured 2026-10-18); multi-user latency knob, flip per launch |
| `--min-free-slots-delay` | 1 | absent | S3 A/B on the pre-adoption line: C4 −10.3 / C8 −7.0 / C16 −10.7 % — re-measure on this line before adopting |
| clock cap | 2200 MHz | 2236 MHz fleet lock | owner clock policy |


### Measured: aff52fa5 parity A/B/C (2026-10-26 evening, quartet `.31`–`.34`)

Three one-boot arms on the shipped image, same window, watchdog on every boot, serve logs harvested
before each stop (receipts `~/benchmarks/ds4-1017-parity-20261027/` on the head; protocol tools:
`sparkDash` prompt from MiaAI-Lab/sparkDash `754f40a` "Release 1.8.8" and speedbench `e95a638` =
"0.3", both driven against the live endpoint). **A** = strict production parity (the seven adopted
defaults plus the four contested knobs); **B** = the pre-adoption line (the seven disabled);
**C** = the as-committed defaults (seven on, four off).

| metric | A strict | C shipped | B old | upstream |
|---|---:|---:|---:|---:|
| speedbench ALL geomean (73 prompts) | **89.14** | **86.82** | 86.12 | 87.5 |
| speedbench prose geomean | 66.43 | 64.50 | 63.77 | 64.7 |
| speedbench longctx / code / structured / agentic / multilingual | 91.34 / 109.98 / 112.80 / 97.25 / 71.71 | 88.35 / 106.36 / 109.79 / 96.12 / 70.30 | 84.55 / 105.62 / 110.48 / 97.30 / 69.34 | 91.0 / 106.8 / 109.5 / 98.3 / 70.0 |
| sparkDash prose c1, decode window (ttft excluded) | *(derived, not run:* 256/(2.953−0.215) ≈ 94.8*)* | **90.77** | — | 91.3 |
| sparkDash prose c1, wall incl. TTFT | 86.70 | 84.08 | 84.10 | — |
| house 4096 thinking-on | 37/37 | — | 37/37 | — |
| needle 32k / 131k | 10/10 / 10/10 | — | 10/10 / 10/10 | — |

Verdicts: the **shipped line is at parity with upstream** — −0.8 % speedbench ALL, −0.3 % prose
category, −0.6 % sparkDash prose decode window, every category within ±3 % (our 2236 MHz clock lock
vs their 2200 cap is ≈ +1.6 % in our favour, so config-equal the residual is ≈ 2 %; no win claimed).
**Only the within-boot comparisons against upstream are claimed.** The cross-arm deltas are
**boot-order-confounded**: TTR degraded monotonically across the three boots (A 190.6 s → B 235.9 s →
C 435.8 s, the last after the pool outage/remount), and Arm B's own five prose runs fall 85.66 →
84.1 → 82.33 inside its boot while Arm A's are flat. So "A beats B" is partly "A ran first".
What that leaves: the seven adopted defaults are **sub-threshold and not banked** (C vs B +0.8 % ALL,
order-confounded on both sides); they ship as **config identity**, justified by C's own parity with
upstream. The four contested knobs **stay arm-only** — not because a config win is refuted (A vs C
+2.7 % is order-confounded too) but because their measured costs elsewhere stand: 8192 chunks give up
the 2.35× 1M-prefill win, interval 2 was 17–28 % of ladder throughput, delay 1 lost 7–11 % at C4–C16.
A re-measure with arms interleaved (or C re-booted after A) is the prerequisite for any promotion.
**Formula discipline:** the decode-window comparison rests on an accounting **inferred from the
ratio, not read from code** — DecodeBench is absent from the sparkDash 1.8.8 checkout, so its
formula could not be inspected. The inference: upstream's own two protocols give 91.3/64.7 = 1.411;
wall-inclusive tok/s (completion_tokens ÷ wall, TTFT included) gives us 86.7/66.43 = 1.305, with the
missing ~8 % exactly the ~215 ms TTFT share of a ~2.95 s run; excluding TTFT gives 90.77/64.5 =
1.407, matching upstream. If sparkDash's bench actually includes TTFT, the 91.3 comparison is
invalid and the wall figure is the comparable one.

**What the 1017 base needed that V4.1 did not.** Same architecture and same quant
(`config.json` byte-identical between the two repos, sha256 `8be45ce0…`: fp8 block weights with fp4
experts, unchanged vision config), so the engine and the adapter carry over unchanged. Two things
did not: the refresh ships **no `chat_template.jinja` by design** (its card replaces the Jinja
template with `encoding/encoding.py` and the `deepseek-recipe` toolkit), which the mod now stages as
a symlink farm beside the checkpoint (`ensure_template_overlay`, see the mod's README); and the
image's `pack_engram.py` derives each rank's packed Engram shards from the checkpoint's
`model.safetensors.index.json`, so the pre-refresh pack is invalid — shards 47/48 are
`76a05106…/9dc51433…` now, and `/cache/runtime/engram` must be empty (or re-packed) before the first
boot on the new base. A packed shard is an *optional* acceleration whose absence costs the
checkpoint fallback, not correctness, so the launcher re-packs per rank in the background.


Ladder continuity (the c 1/2/5/10, depth 0, pp 2048, tg 128, 5-runs profile, run `--skip-run` on the
same shipped-line boot): C1 **70.41 ± 10.66** (warm-4 66.02 ± 4.80), C2 83.44, C5 127.27, C10
**160.88 ± 17.48** (warm-4 166.42) — against the adoption boot's 64.08 ± 3.66 / 152.24 ± 13.88 this
is inside the profile's documented 7–25 % inter-boot noise floor: continuity, no claim. Within-boot
C1 spread was 61.7–88.0, so single-boot ladder C1 numbers on this lane are weak evidence.
Receipts `~/benchmarks/ds4-1017-parity-20261027/armC/armC-ladder.{json,csv}`.

### Measured: TP=4 ladder and suite

Two same-config boots on the **v2.3 serve line** (0.80 static, 4096-token chunks, the 9.4M pin) in
one 2026-10-18 TP=4 window, on
`benchmarking/concurrency-ladder.yaml` (depth 0, 2048-token prompts, 128-token replies, prefix
caching, 5 runs/cell). `±` is the **sample sd of the per-run decode samples**
(`is_context_prefill_phase: false`); the receipt JSON's own `tg_throughput.std` is the
population sd, 0.894× these.

| cell |   boot A (`knapcio-ladder`) | boot C (`knapcio-ladder-suiteboot`) |    A→C |
|:-----|----------------------------:|------------------------------------:|-------:|
| C1   |   69.65 ± 11.51 (56.8–87.9) |            69.28 ± 5.25 (64.0–77.5) | −0.5 % |
| C2   |    89.89 ± 3.57 (85.5–95.4) |            86.40 ± 3.59 (80.3–89.6) | −3.9 % |
| C5   | 113.44 ± 6.84 (105.1–123.6) |         108.78 ± 14.19 (86.5–125.4) | −4.1 % |
| C10  | 115.36 ± 6.62 (107.7–123.1) |         116.27 ± 6.22 (105.2–119.8) | +0.8 % |

Per cell (C1/C2/C5/C10), pp t/s: boot A 3703 / 4004 / 4532 / 4849, boot C 3674 / 4125 / 4567 /
4671; TTFT ms: 556 / 1018 / 2167 / 3188 and 560 / 993 / 2029 / 3347.

**C1 is the pooled number, not any one cell.** Four same-config C1 takes in this window — 69.65
(n=5, boot A), 66.40 (n=10, boot A, second bench, `knapcio-c1-extra`), 64.16 (n=5, the γ=5 arm
of the pair, `gamma-p1-g5`), 69.28 (n=5, boot C) — pool to **67.18 ± 6.97 t/s, n=25, CV 10.4 %,
range 56.4–87.9**. That pool, not a 5-run cell, is what the v2.4 baseline's **59.21 ± 3.54**
(3 runs, one boot — `attic/ds4/AGENTS.md` §12.17) is compared against: **+13.5 % in the means,
with overlapping intervals**. The 81.0 read off the earlier 1017 boot is 2.0 σ above the pool's
mean — a warm-cache draw, not a weight property. Only an interleaved v2.4-vs-1017 A/B settles a
C1 delta; this pool narrows the question and does not close it. C2 is the lane's first cell taken
at exactly 2, C5/C10 its first at 5 and 10, so the C4/C8/C16 row above is a different shape, not
a comparison.

**Boot facts, both boots.** KV pool **9,277,952** full tokens — the launcher's 9.4M pin is
clamped to the engine's profiled value, never refused — with swa 51,712 / c4 2,319,488 / c128
72,484 (`DSV4 pool sizes: …`). TTR **487.8 s port / 501.7 s HTTP** (boot A; task
`a2e141223b52793c_7afff0589a33`), 491.9 / 505.7 s (boot C, same deployment id, relaunched).
`ROCE_TP8_READY` reports `world_size 4` on all four ranks, `Engram shards present for rank r/4`
on all four (no pack on either boot), and the 1017 template overlay resolves on the serving rank
(`Using default HuggingFace chat template with detected content format: openai`, once).
`/v1/models` → `deepseek-ai/DeepSeek-V4.1-Flash-1017`, `max_model_len` 1048576.

**Standard suite (boot C, one serve, `eval-suite.py` 1.0.1).** contract ok; house **36/37** —
easy 19/19, hard 17/18, the one miss `hard-rev` (reply `nrukraps`); needle **3/3 at each of
32,768 / 131,072 / 983,040** (top rung reached 981,950 prompt tokens, 31 min for the ladder);
tool-eval-bench **90** — 27/30, 15 scenarios, 13 pass / 1 partial (`TC-14`) / 1 fail (`TC-03`,
`wrong_args`), profile `benchmarking/standard-suite.yaml`, ref v2.6.0.

**The two open accuracy legs were closed on 2026-10-22** (same recipe and node set, one fresh
four-node boot, task `sparkrun_a2e141223b52793c_7afff0589a33`): hard **ARC 93.5 %** (187/200) and
**GSM8K 97.5 %** (195/200), thinking off, seed 1234, `--hard-limit 200`, **0 errors / 0 empty
replies**, both legs in one serve (427.6 s, suite 1.0.1, verdict `ok`). `/v1/models` at
`max_model_len 1048576`, Engram packed on both layers (hit_rate 100 %). Receipt
`~/benchmarks/tp4-20261022/knapcio-arc-gsm8k/` (`REPORT.md`, `suite/hard/`, `serve-node0..3.log`).

**DSpark γ=3 is a proven negative on this image.** Booted with `-o dspark_block_size=3`, every
rank logs `DSpark gamma mismatch: using gamma=3 (from speculative_num_draft_tokens=4) but draft
config block_size=5` and then all four die at decode-graph capture —
`adapter/verify_cap.py:308` → `dspark_planner.py:267`,
`RuntimeError: Sizes of tensors must match except in dimension 2. Expected size 5 but got size 4`
(~8 min in; the engine's own `DSV41_VERIFY_CAP=conf:0.1` builds a size-5 confidence tensor
against the runner's 4 verify tokens). Only the checkpoint's block size 5 coheres end to end, so
**no γ=3 number exists and no gamma delta can be quoted**; the γ=5 arm of that pair is the
64.16 ± 7.97 take in the C1 pool. The knob is reachable at all only since 2026-10-18:
`defaults.dspark_block_size: 5` in the recipe, `--dspark-block-size` in the launcher (applied
after `apply_recipe_env`), because `-o env.DSPARK_BLOCK_SIZE=` was silently clobbered by the
launcher's `RECIPE_ENV`. Shipped behaviour is unchanged (5). Full mechanism and the file:line
chain: `attic/ds4/AGENTS.md` §12.18.

Receipts: `~/benchmarks/tp4-20261018/` — `knapcio-ladder.*`, `knapcio-c1-extra.*`,
`knapcio-ladder-suiteboot.*`, `knapcio-suite/`, `knapcio-teb.*`, `gamma-p1-g5.*`,
`serve-p1-g3.log`, `knapcio-serve.log`, `knapcio-launch.log`, `knapcio-models.json`.

### Measured: the v2.4 serve line

Three TP=4 boots (`.30`–`.33`, one four-node job at a time, `--transfer-mode local`) on the same
image (`…:canary-roce@sha256:acfc331a…`), the same checkpoint pin and the same
`benchmarking/concurrency-ladder.yaml` as the two boots above. They differ only in the launcher's
serve line. `±` is the **sample sd (ddof 1)** of the five per-run decode samples; each receipt
JSON's own `tg_throughput.std` is the population sd, 0.894× these.

| cell | interval **on**, 7.5M pin (`ladder.json`) | interval off, 7.5M pin (`pd-off/`) | interval off, 6.85M pin (`confirm/`) |
|:-----|------------------------------------------:|-----------------------------------:|-------------------------------------:|
| C1   |                 60.22 ± 13.00 (39.0–71.4) |          51.84 ± 17.68 (23.4–64.2) |            53.40 ± 21.35 (19.5–69.9) |
| C2   |                  73.16 ± 4.96 (68.9–81.6) |           88.35 ± 6.33 (81.7–96.7) |            82.02 ± 10.14 (71.0–94.8) |
| C5   |                95.10 ± 14.66 (69.3–106.0) |        131.83 ± 8.50 (122.4–139.7) |         130.97 ± 10.50 (117.4–143.4) |
| C10  |               101.49 ± 10.45 (89.3–114.2) |        123.49 ± 8.45 (114.3–135.1) |          119.79 ± 8.09 (107.5–127.1) |
**(a) The image pin moves nothing.** All five TP=4 SGLang boots in this document (boots A and C
above and these three) ran the same image digest (`acfc331a…`, read from each boot's `bench.log`),
so no decode change is attributable to it. The v2.4 *line* with its interleave flag on was slower
than the v2.3 line on every cell: C2 −17.0 %, C5 −14.4 %, C10 −12.4 % against the v2.3 line's
means (89.1 / 111.1 / 115.8 t/s). Whatever the v2.4 line buys, it buys with the flag off.

**(b) `--prefill-decode-interval 2` costs 17–28 % of ladder throughput and ships off.** Against the
same-pin (7,500,000) interval-off boot: C2 73.16 → 88.35 (−17.2 % with the flag on), C5 95.10 →
131.83 (−27.9 %), C10 101.49 → 123.49 (−17.8 %). It is a multi-user *latency* feature (a short
request is answered mid-prefill), not a throughput one. `PREFILL_DECODE_INTERVAL: "0"` is the
launcher default; the knob is in `AB_ENV`, so `-o env.PREFILL_DECODE_INTERVAL=2` turns it back on
per launch. At 0 the flag is omitted entirely (`launcher.py:357-382`), so the engine default
applies.

**(c) With it off, C5/C10 beat the v2.3 line; C2 does not.** C5 131.83 (pd-off) and 130.97
(confirm) against 113.44 / 108.78 — **+18.7 % / +17.9 %** on the line's 111.1 mean, +16.2 % /
+15.5 % against its best cell. C10 is **+6.6 % / +3.4 %** on the mean (123.49 / 119.79 vs 115.8)
and +6.2 % / +3.0 % against its best (116.27). C2 against the line's best cell is −1.7 % to −8.8 %
— at or under the v2.3 cells, not above them — so the v2.4 line's gain is C5 and C10, not C2.
The pin change between the two off boots (7.5M → 6.85M) is inside their spreads and is not a
throughput factor.

**(d) The C1 cells are cold-contaminated — none is the arm's C1.** Every ladder's first run is
19–39 t/s and the cell mean is set by the ramp: 39.0 / 64.5 / 57.4 / 68.8 / 71.4 (on), 23.4 /
45.6 / 62.3 / 64.2 / 63.8 (off, 7.5M), 19.5 / 45.5 / 63.4 / 69.9 / 68.7 (off, 6.85M). These are
first-ladder-on-a-cold-boot numbers, not the arm's single-stream figure. The pooled
**67.18 ± 6.97** (n=25) above stays the C1 reference until an interleaved C1 re-take on the
shipped line.

**The pool pin: formula, measurement, correction.** At 0.78 the engine's own budget arithmetic
predicted 7,687,277 full tokens — 9,277,952 measured at 0.80, minus 1,564,260 for the smaller
static pool (0.02 × 121.7 GiB / 1670.75 B per token), minus 26,415 for 64 extra prefix tails
(384 SWA slots × 1,795.8 B each); the arithmetic is pinned in
`tests/test_ds4_recipes.py:1326-1336`. The boot measured **6,993,408**, so that formula
under-estimated the tails' cost by ~0.7M tokens
(`max_total_tokens=7500000 is larger than the profiled value 6993408. Use the profiled value
instead.`, `pd-off/boot-evidence.txt`, 21:33:43Z). A pin at or above the budget is silently
clamped, so the pin became **6,850,000** (97.9 % of the measured budget). The confirm boot reports
**6,849,792** with **no clamp line** — the pin floored to the engine's 256-token page
(6,850,000 → 256 × 26,757) — and `available_gpu_mem` 17.53 GB against 16.70 GB at the clamp. The
boot line to read is `max_total_num_tokens=…`, then `chunked_prefill_size=16384`
(8192 on the pre-2026-10-24 receipts),
`max_prefill_tokens=16384`, `max_running_requests=16`, `context_len=1048576`. The guard is
`tests/test_ds4_recipes.py::test_launcher_v24_serve_line`: it asserts 0.78 / 16384 / 16, that the
pin is > 0 and **below 6,993,408** ("must stay under the MEASURED value"), that the default
assembly is `--swa-prefix-tails 128 --watchdog-timeout 1800 --sleep-on-idle --enable-deepseek-v4-fp4-indexer`, and that a launch-time `0` disables each
knob. It deliberately does not pin the exact integer: any value under the measured budget is
safe, and every boot re-derives it.

The cost is real: 6.85M page-shared tokens holds **six** full 1M contexts, where the
0.80 / 4096 line's 9.28M held nine.

**Quality on the new line was not re-taken.** The house battery ran on the interval-**on** boot
only — **36/37** (easy 19/19, hard 17/18; `house/summary.json`) — and neither interval-off serve
ran a quality leg, so that number transfers to the shipped line by assumption, not measurement.

**Receipts.** `~/benchmarks/ds4-v24-line-20261018/`: the interval-on boot is `ladder.{csv,json,yaml}`
+ `house/` + `serve-evidence.txt` (the retained serve-log slice is the bench window, so that
boot's own startup lines — its clamp included — were not captured; its launch line was recorded
in `mad-science/TODO.md` at the time, and the slice does show 8192-token prefill batches
(`#new-token: 8192`), `pd-off/boot-evidence.txt` + `ladder.*`, and
`confirm/boot-evidence.txt` + `ladder.*`. Both interval-off `boot-evidence.txt` files prove the
off state in `server_args`: `prefill_decode_interval: 0`, `swa_prefix_tails: 128`.

### Measured: 2026-10-22 live baseline boot (online, scheduler-placed)

The owner's verbatim command, no flags — the recipe's `min_nodes: 4` plus the default cluster's
hosts did the placement:

```bash
sparkrun run deepseek-v4.1-flash-knapcio-tp4-1m-sglang
```

| | |
|:--|:--|
| Task | `sparkrun_a2e141223b52793c_d7960e70d961` (containers `…_node_0`…`_node_3`) |
| Rank set | `.30` (head) `.31` `.32` `.33` — "4 of 6 hosts from default cluster 'WOPR' (occupancy-sparse scheduler)". Not chosen by hand: `-H` was not passed |
| TTR | **544 s** to `The server is fired up and ready to roll!` / first `/v1/models` 200 (~68 s of it weight load, 48/48 shards per rank) |
| `max_model_len` | **1,048,576, unclamped** — what the engine reports, matching the recipe |
| KV pool | **`max_total_num_tokens=6,849,792`** = 97.9 % of the 6,993,408 budget at 0.78, `max_running_requests=16` |
| House | **37/37** (easy 19/19, hard 18/18), `--max-tokens 4096`, **thinking on**, 30.9 s for all 37 items — vs the historical **36/37** |
| Needle | **5/5 at ~999k prompt tokens** (998,446 / 997,583 / 999,044 / 999,281 / 999,241; 592.8 / 626.2 / 550.1 / 567.9 / 543.9 s), serial c1, depths 10–50 %; **depths 60–100 were NOT attempted** (the serve became production traffic — a 10-min 1M prefill on 16 slots would have blocked the handover), so this is five depths at the full window, not the whole ladder |
| Ladder | C1 **60.20** / C2 85.13 / C5 114.87 / C10 **116.86** t/s, n=5, decode rows only (`is_context_prefill_phase: false`), `--skip-run` on this same boot, 4/4 tasks in 143.8 s |
| Receipts | `~/benchmarks/knapcio-tp4-20261022/` on the head: `REPORT.md`, `boot.log`, `perf-ladder.{yaml,json,csv}`, `sparkrun_serve.log`, `battery-thinking-on.json` |

**Every cell above carries this session's own traffic.** The rank set is `.30`–`.33`, which are the
fleet's inference nodes: the same four ranks were answering the agent fleet's requests — this session's
included — while the ladder, house and needle legs ran, so the numbers are contended by traffic the
benchmark campaign itself generated. The C1 deficit against the historical 69.28 is therefore `LIKELY`
self-inflicted contention rather than a property of the arm, `SPECULATIVE` because nothing was measured
with and without that traffic in the same window; and 69.28 is not a like-for-like control in any case,
having been taken under different traffic conditions and a different node set. The clean comparison
needs a window in which the ranks answer nothing else.

**JSON completeness (checked, because a previous C10 row was non-evidence).** `perf-ladder.json` was
re-parsed after the run: 21,898 bytes, `model = deepseek-ai/DeepSeek-V4.1-Flash-1017`,
`max_concurrency = 10`, four records, each with `pp_throughput`/`tg_throughput` means and five
`values`, `is_context_prefill_phase: false` on every row. The C10 row exists and parses.

**C1 gap is an open question, not a regression.** C1 60.20 sits below the v2.3 reference 69.28 and
below the v2.4 interval-off 123.49-class C10 shape it otherwise matches; the rank set here includes
the **head node `.30` as a TP rank**, which also carries the control's ssh duties —
whereas the historical 69.28 came from a different node set. The clean test is a same-window
`.31`–`.34` boot once `.34` is a resident (it is not a rank here), and it was deliberately **not**
run in this window. C10 (116.86) is at the historical 116.27, so the shortfall is concentrated at
low concurrency, which is what a busy head rank would cost first.

### Measured: ds4 prefix-cache remediation (2026-11-17)

Symptom, read from the 4-day production serve (`b020d2dd…`, up 2026-11-12T18:38Z):
`max_total_num_tokens=2,792,704` with `kv_evictable_tokens` at 100 % of the pool
and `evicted_tokens_total=2.18e8`. A census of node_0's prefill lines over 103.5 h
(2026-11-12 18:44:06 → 2026-11-17 02:30:03) reads: 35,490 prefill batches;
256,663,726 new tokens; 2,128,067,584 cached tokens; 3,342 cold runs, of which
**1,884 are "big" (>3,000 new tokens), totalling 196,760,289 tokens = 76.7 % of
everything prefilled**; 7.34 big cold runs per 1M prefilled tokens; 64 hours
carried at least one, p50 14/hour, max 135. A cold run is a radix-cache miss on a
whole agent session's prefix — the pool had evicted it between turns.

Attribution: the recipe's `env:` carried no loader override, so the launcher's
`DSV41_FAST_LOAD=1` default ran; the fast loader's post-load `MemAvailable`
profile budgeted 6.59 GB and the engine sized `full_token=2,792,704` from it
(`bytes_per_full_token=1670.75`). The stock loader at the same
`mem_fraction_static=0.78` profiled 6,999,040 on the 8,192-token chunk line the
2026-10-22 boot ran, and the launcher's `MAX_TOTAL_TOKENS_STOCK` pin clamps to
the measured 6,849,792 (11.44 GB of KV) — the pool that baseline table above
served.

Decision (2026-11-17): production `env:` sets `DSV41_FAST_LOAD: "0"`, so the
pool rises 2.20× (measured) and boot time (544-637 s TTR vs ~290 s) is paid once
per restart. HiCache
is the **deferred second lever, not the first**: on GB10 the host tier is the same
unified LPDDR5X, so it adds no capacity — it converts eviction loss into
restore-by-copy at ratio × device-KV bytes — and DSV4 accepts only
`--hicache-ratio` (not `--hicache-size`), through
`build_deepseek_v4_hicache_stack` (`mem_cache/hybrid_cache/hybrid_pool_assembler.py`,
pinned tree `sglang 0.0.0.dev1+gda64c5cbb`).

Boot gate (2026-11-17 window, task `b020d2dd178343a5_510ded98367b`, node_0 on
`.31`, containers started 02:48:56Z): TTR **637 s**; `DSV41_FAST_LOAD=0` in the
container env; launcher receipt `MAX_TOTAL_TOKENS=6849792`; the stock loader
profiled `available_bytes=11.80 GB` → **`full_token=6,138,368`** (pools
swa=100,864, c4=1,534,592, c128=47,956), so the pin **clamped** (one
`max_total_tokens=6849792 is larger than the profiled value 6138368` line,
never a refusal) and `sglang:max_total_num_tokens=6.138368e+06` is what serves —
**2.20×** the 2,792,704 baseline. The 2026-10-22 stock boot's 6,849,792 came at
8,192-token chunks; this boot's 16,384 line profiled lower, and 16,384 was kept
because the needle below passes without it. Chunk size is the untested candidate
for the difference, not a demonstrated cause — no 8,192-token re-boot was run.
`MemAvailable` after boot
15.4–16.8 GiB per rank; the 940k needle dipped `.31` to 5.59 GiB and recovered
to 12.0 GiB. Depth0 ladder (n=3, decode rows): C1 **61.17** / C4 115.24 /
C8 150.71 / C16 128.88 t/s — C4/C8/C16 at −0.8 %/−5.6 %/−15.1 % against the
2026-10-26 control, inside the 20 % band. House **37/37** (easy 19/19, hard
18/18). Needle **PASS at depth 90 %**, 939,660 prompt tokens in 467.3 s.
Warm-prefix probe: a 28,459-token prompt's second send reports
`cached_tokens=28,160` (98.9 %).

Live gate (pre-registered 2026-11-17, **rescheduled by the owner the same day to
the next declared TP>=4 window** — this was a targeted session, so the read is not
tied to wall-clock hours from this boot): re-run
`python3 ~/benchmarks/ds4-prefix-cache-20261117/census.py <` a fresh
`docker exec <task>_node_0 cat /tmp/sparkrun_serve.log` in that window, on a log
carrying ≥ ~1M steady-state prefilled tokens. A boot restarted since is equally
valid — the comparison is against the saved baseline, not a particular boot.
PASS = `share` ≤ 0.40
and `big_per_million` ≤ 3.67 with `kv_evictable_tokens` reaching ≥ 90 % of
`max_total_num_tokens` at some point; NOT YET (share high, pool never saturates)
= the loss is not eviction: first the cheap discriminator
`-o env.SWA_PREFIX_TAILS=0` (upstream SGLang #35129 records an SWA tombstone veto
on multi-chunk prefixes, and this serve runs SWA-bounded-replay + 128 tails +
16,384 chunks — `DEEPSEEK.md:807-818`), then a queue row; FAIL (share
high, pool saturated) = escalate to HiCache. HiCache sizing is **derived, not
pre-committed**: after a warm ~999k prefill, read `MemAvailable` on all four
ranks and set
`ratio = floor_to_0.1((MemAvailable_gib − 7.0) × 1.0737e9 / device_KV_bytes)`
clamped to [0.1, 0.5] (`device_KV_bytes` = `max_total_num_tokens` × 1,670.75 B;
the head rank binds), with a 1.5M-token mechanism-proof boot first.
`--hicache-ratio` is the only DSV4 sizing knob, and on a unified pool each GiB
of host tier is a GiB the next device profile cannot use — 1.0737e9 / 1,670.75 B
= **641k device tokens per GiB**. Baseline for both numbers:
`.scratch/ds4/prefix-cache-20261117/control/baseline-census.txt`.

Receipts: `~/benchmarks/ds4-prefix-cache-20261117/{control,boot,live}/` on the
head and `.scratch/ds4/prefix-cache-20261117/` locally; `control/baseline-census.txt`
holds the pre-change census and `census.py` the parser.

### Measured: the `aff52fa5` overlay survey arms (2026-10-26 window 4)

All four speedup-survey flag arms measured on this lane's shipped line (boots on `.31`–`.34`,
receipts `~/benchmarks/tp4-window4-20261026/`, analysis in `DEEPSEEK.md` §8.4/§10.3/§10.4/§10.8):

| arm | lever | verdict |
|:--|:--|:--|
| candidate 6 — `reasoning_effort` high vs max | request-level, thinking on, paired 10 tasks × 2 rounds | **2.96 %** paired reasoning-token saving (878 → 852), pass 10/10 both arms, 0 flips — below the 10 % bar and the TP=2 precedent's 10.6 %; keep `high`, no ship case. The knob is wired: the template default IS `high` (chat-default ≡ high byte-identical; `max` moves `hard-rev` 82 → 119 tokens) |
| S1 — `--enable-cache-report` | reporting only (reach via `-o env.EXTRA_SGLANG_ARGS=…`; a bare `-o extra_args=` is inert on the sglang runtime) | **the radix cache already reuses**: repeats 2–8 report `cached_tokens` 28,928/28,952 at 32K and 119,552 at 131K (99.8–99.9 %), revisit TTFT 0.29 s / 0.46 s; the no-flag boot collapses TTFT identically but reports nothing — the 2026-10-06 "zero-hit" read (§8.4) was the missing usage field, not a dead cache |
| S2 — `--schedule-policy lpm` | alongside cache-report | **null** — hit fraction and revisit TTFT identical to S1 (28,928 / 119,552 cached; 0.29 s / 0.46 s); fcfs stays |
| S3 — `--min-free-slots-delay 1` | same-line A/B vs a plain-arm control boot, depth0 ladder 3 runs/cell `--fresh` | **measured negative — do not ship**: C4 104.20 ± 6.08 vs 116.20 ± 7.47 (−10.3 %), C8 148.44 ± 7.32 vs 159.61 ± 8.71 (−7.0 %), C16 135.61 ± 12.44 vs 151.80 ± 6.69 (−10.7 %); max running-req 15 (treatment) vs 16 (control). The plain control's C8/C16 (159.6/151.8) also prove the shipped line's gain over the v2.4-era depth0 control (§7.4's 107.5/115.9) is the serve-line change, not any flag |

The 2026-10-22 "online baseline" C1/C4 rows above are **not** comparable to the S3 A/B: that boot ran
under fleet traffic on different ranks; the S3 pair is same-line, same-profile, back-to-back boots.

### What it serves

A 1M-context chat/completions server for the official release weights, **including
native image input** (the image's own smoke test sends a generated PNG through
`/v1/chat/completions` on every boot). A per-node-Engram design: the model's two
203 GB Engram tables cannot coexist with the weight shards in a Spark's 128 GB
unified pool, so they are packed to node-local NVMe and streamed on demand. The
engine, kernels and reader come from the vendored image; this repository supplies
the recipe and the pre-launch mod (`recipes/ds4/mods/dsv41-sglang-overlay/`).

Provenance: this lane adapts
[`knapcio/DeepSeek-V4.1-Flash-4x-DGX-Spark-TP4`](https://github.com/knapcio/DeepSeek-V4.1-Flash-4x-DGX-Spark-TP4)
(a downstream of MiaAI-Lab's recipe) onto sparkrun. The launcher, adapters, b12x
kernels and measurement design are upstream's, kept under their licenses. For
provenance, boot gates and limits in full, see [`attic/ds4/AGENTS.md`](../../attic/ds4/AGENTS.md).

### Run it

```bash
sparkrun run recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml
# or name the nodes (TP=4 = one rank per node):
sparkrun run recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml \
  -H <node1>,<node2>,<node3>,<node4>
```
Two parity-verification arms for the `aff52fa5` comparison (booted back to back, measured with
sparkDash + speedbench on the head; launch via the WOPR cluster profile — a bare `-H` builds an
anonymous cluster whose default model-distribution settings can attempt a 510 GB fan-out, and name
hosts by real IP: dot-aliases crash sparkrun 0.4.2's `socket.getaddrinfo`):

```bash
# Arm A — strict production parity: the seven adopted defaults are already ON;
# add only the four contested knobs.
sparkrun run recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml \
  --cluster WOPR -H <node1>,<node2>,<node3>,<node4> \
  -o env.DSV41_PREFILL_BYPASS=256 -o env.PREFILL_DECODE_INTERVAL=2 \
  -o env.MIN_FREE_SLOTS_DELAY=1 -o env.CHUNKED_PREFILL_SIZE=8192
# Arm B — current shipped line: disable exactly the seven adopted defaults.
sparkrun run recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml \
  --cluster WOPR -H <node1>,<node2>,<node3>,<node4> \
  -o env.DSV41_CERT_HEAD=0 -o env.WATCHDOG_TIMEOUT=off \
  -o env.SLEEP_ON_IDLE=off -o env.ENABLE_DEEPSEEK_V4_FP4_INDEXER=off
```

### Requirements

- **Four DGX Spark GB10 nodes, all idle** (TP=4 needs four nodes).
- **The pinned checkpoint in each node's own Hugging Face cache** — the cache is
  per-node, and the pin is a revision every node cache already holds, so a launch
  distributes nothing. Expect ~510 GB per node only if you re-pin to one no node has.
- **The image**, pulled from Docker Hub by sparkrun under its default distribution
  config; no local build is required.
- **~47 GiB node-local disk per node** for the packed Engram shards. The launcher
  packs them automatically on first boot (detached), so normally you do nothing.
  To pre-warm or debug by hand, run the packer (`/opt/dsv41/scripts/pack_engram.py`)
  inside the serving image on each node with the node's rank.

No host bind mounts are used: Engram shards, boot state and JIT caches all live
under sparkrun's managed runtime cache, mounted at `/cache/runtime`.

- **Disk residency for the four ranks, measured 2026-10-22.** The `-1017` body must be a complete
  per-node tree; the plain `deepseek-ai/DeepSeek-V4.1-Flash` repo is a *builder* input (Engram
  shards 47–48, `tools/build-dsv41-combined.py`), not a boot input, and only one copy is kept
  cluster-wide:

  | node | `-1017` body (`du -s` on `hub/models--…-1017`) | plain `V4.1-Flash` | free `/` after the 2026-10-22 sweep |
  |---|---|---|---|
  | `.30` | complete, 498,351,024 KB (475.2 GiB) — head of the 2026-10-22 boot | removed | 117 G |
  | `.31` | complete, 475.2 GiB (real-file snapshot; `blobs/` holds only `config.json`'s target) | **present — the only copy** | 794 G |
  | `.32` | complete, 475.2 GiB | removed (`hf cache rm`, 510.3 G) | 1.1 T |
  | `.33` | complete, 475.2 GiB | removed (510.3 G) | 1.2 T |
  | `.34` | **complete, 498,350,468 KB** — all 57 snapshot entries byte-size identical to `.31` (diff of size+name lists empty); the 556–608 KB `du` delta is filesystem/metadata, not a short file, and no rsync remained at the end | removed (510.3 G) | 506 G |
  | `.35` | absent | removed (510.3 G) | 705 G |

  Re-measured 2026-11-08 on `.30` and `.31` (identical trees): `du -s` and `du -sL` both
  498,350,679 KB on `models--deepseek-ai--DeepSeek-V4.1-Flash-1017`, snapshot `1bae0e10` with 57
  top-level entries and 82 real files (83 through `-L` — `config.json` is the only symlink, into
  `blobs/`), apparent bytes 510,311,045,295 (475.26 GiB). The column's `du -s` is on the repo
  directory, which includes `blobs/`, so it counts bytes; a `du` on `snapshots/<rev>` alone reads
  475.2 GiB here only because this tree is real files — on a symlink-farm/xet cache it reads the
  link paths (8,179 B for a complete 442.87 GiB body, 2026-11-08), so resolve presence with
  `du -sL`, `find -L <snapshot> -printf '%s'` or `hf cache verify`, never plain `du` on a snapshot.

  A body transfer has **exactly one owning session**. Measured 2026-10-22: two sessions each believed
  they owned the same `.31`→`.34` copy, one killed the other's `rsync` pids, and rsync deleted its own
  temp files — the destination went from 390 GB (78 %) back to 307 GB (60 %), ~83 GB of progress
  destroyed about seven minutes from completion. Check `ps -o pid,ppid,lstart,args` before signalling
  anything on a node (a pid you did not create is someone else's work), and do not move a body over the
  management subnet while a RoCE copy is on the critical path — use
  the plane-A/plane-B rail addresses.

### Knobs a user cannot infer
- **`max_model_len` is per-request; the KV pool is separate and pinned.** The
  overlay launcher pins `MAX_TOTAL_TOKENS` per mode (6,849,792 on the stock
  loader; unpinned under the fast loader, where the engine's own profile is the
  only accurate number) at `mem_fraction_static=0.78` and
  `chunked_prefill_size=16384`. The pin must stay under the *measured* budget —
  a larger pin is *clamped* to the engine's own profile, never refused
  (measured 2026-11-17 at 16,384 chunks: profiled **6,138,368** under the 6.85M
  pin; the 2026-10-22 8,192-chunk line served 6,849,792; 6,993,408 was a 7.5M
  pin's clamp). Re-derive it by reading
  `max_total_num_tokens=` on every boot (§"Measured: the v2.4 serve line" has the
  method); `-o env.MAX_TOTAL_TOKENS=0` unpins.
  The pool is **page-shared, not extent-reserved**: 16 concurrent requests
  each declaring ~1M tokens were all admitted (the bound is the
  `MAX_RUNNING_REQUESTS=16` cap and total actual tokens, not a per-stream
  reservation). Keep `mem_fraction_static` at 0.78 — the 16384-token chunks need
  the headroom (a 1M prefill at 0.78 leaves the head 5.7 GiB, at 0.80 only 2.7
  GiB), and higher has wedged nodes.
- **The two v2.4 flags are per-launch switches.** `--swa-prefix-tails 128` ships on
  (the engine default is 64 at 16 slots); each extra tail is one sliding window plus
  a page (384 SWA slots), so the 64 extra cost 26,415 tokens of budget and buy room
  to keep a 388K session cached (revisit 1.5 s instead of an 89 s re-prefill).
  `--prefill-decode-interval 2` ships **off**:
  measured cost **17–28 %** of ladder throughput at C2/C5/C10, and it is a
  multi-user latency feature (`-o env.PREFILL_DECODE_INTERVAL=2` to enable). Both
  are `AB_ENV` keys, and `0` omits the flag rather than passing it.
- **`DSV41_FAST_LOAD` lives in the launcher, not the recipe's serve flags.** The
  launcher's `RECIPE_ENV` default is `"1"` (shipped 2026-10-22, owner decision:
  ~220 s saved per boot over the pool). The eager path cuts engine start from
  343 s to ~124 s but shrinks the host's allowed KV budget; upstream's own docs
  quote 3–6 % at EP2 (`docs/fast-load.md`) and the older 3–13 % in its README
  summary, while the EP1 slab rework "gave back ~0.7M tokens". The lane's EP1
  observed delta is far larger and boot-variable: 2.79M (2026-11-12) to 6.79M
  (2026-10-02) across boots, which saturates a 16-slot 1M-context serve's radix
  cache. The key is an `AB_ENV` key, so a recipe `env:` entry wins over the
  launcher default, and `-o env.DSV41_FAST_LOAD=1` wins over both (`-o env.KEY`
  writes `recipe.env` directly, `sparkrun/core/resolve.py:150`). The shipped
  production arm sets `DSV41_FAST_LOAD: "0"` (2026-11-17): a long-lived serve
  pays boot time once and then needs the stock loader's 6.1–6.85M-token pool
  (measured 6,138,368 at the shipped 16,384 chunks), not the fast loader's
  campaign-boot latency win.
- **Rollback for the RDMA transport is one launcher line:**
  `SGLANG_ROCE_ALLREDUCE=0`. RoCEnante is the single largest lever measured on
  this lane (1.23–1.81× over NCCL, outside the 7–25% boot-to-boot spread).
- **Prompt-token logprobs are unavailable.** The decoder runs
  `--enable-decoder-swa-bounded-replay` (late layers attend only the last 128 rows
  of a prefill), so a request for prompt-token logprobs (`echo`/`prompt_logprobs`)
  returns **HTTP 400**. Output-token logprobs and prefix cache hits work; greedy
  text is deterministic run to run but not bitwise-equal to a stock-prefill reference.
- **Do not set `DSPARK_SPS_TABLE` / `DSPARK_STS_TABLE`.** The ragged-verify
  scheduling table crashes the NVMe Engram reader on the first mixed batch
  (`AssertionError: engram target-verify expects one equal block per request`).
  The shipped uniform verify-all contract is deliberate.
- **The DSpark verify window (γ) stays at 5 — and γ=3 does not boot at all.** A fork
  pre-registered γ=2 as a win; the on-lane same-window paired A/B (2026-10-10) measured it *losing*
  at moderate concurrency (C4 −5.3%, C8 −2.9%). On this image γ=3 aborts at decode-graph capture
  on all four ranks (`adapter/verify_cap.py:308` → `dspark_planner.py:267`: `Expected size 5 but
  got size 4`), because the checkpoint's DSpark draft block size is 5 and only 5 coheres with the
  shipped `DSV41_VERIFY_CAP=conf:0.1` adapter. The knob is `defaults.dspark_block_size` /
  `--dspark-block-size`; `-o env.DSPARK_BLOCK_SIZE=` does **not** work (the launcher's `RECIPE_ENV`
  is applied over the process env). Evidence: [Measured](#measured-tp4-ladder-and-suite), and
  `attic/ds4/AGENTS.md` §12.18 for the mechanism.
- **The checkpoint revision is pinned in the recipe, not the image.** The image
  bakes `fb2764a5…` but the launcher sets `SKIP_PREPARE=1` and serves the
  sparkrun-distributed snapshot, so `model_revision:` alone decides what is served.
  The pin travels in two copies — the top-level `model_revision:` and
  `env: DSV41_MODEL_REVISION`, which is what the launcher resolves the HF cache
  at (the fleet's pool-era config makes `bind_runtime_models` a no-op, so a repo
  id arrives, not a prepared path) — and
  `tests/test_ds4_model_revision_pin.py` fails if they disagree. The launcher
  never follows the cache's `refs/main`, and refuses (exit 2) when the pinned
  snapshot is absent, is missing any shard its weight index names, or no pin was
  supplied at all. `launch.json` records the baked revision and is **not**
  evidence; the launcher's `resolved checkpoint … at pinned revision <sha>` line
  is. Moving the pin invalidates every receipt in the lane docs.
- **Long-context prefill is flat-cost per chunk, not compute-bound.** Measured on the 2026-10-22
  live boot: 1M prefill runs **~1.7× the per-token cost** of short-context prefill (mean **1738** t/s
  over five ~999k-token requests vs a cold 2048-token pp of **2897** t/s at C1, and **1.97×** against
  the cold 8192-chunk first-chunk median **3428** t/s). The cost is *not* expert all-to-all —
  `routed MoE at EP_SIZE=1` means all 384 experts are local per rank, so no dispatch exists — and it
  is not compute: 40 layers × 495 MFLOP/token ≈ **19.8 GFLOP/token** ⇒ ~0.02 EFLOP for 1M tokens, i.e.
  ~35 TF/s aggregate at 550 s, and ~15 GB/s/rank of weight traffic. What is left is ~122 eager
  **8192-token chunk launches** (prefill CUDA graph is disabled for this model) each costing a flat
  ~4.5 s; per-chunk throughput decays 3428 → 1447 t/s early and then saturates at ~1500 t/s rather
  than following 1/L. **Not run, recorded as the candidate:** `-o env.CHUNKED_PREFILL_SIZE=16384`
  halves the eager launch count at 1M and is the only knob that plausibly moves long-prefill cost
  without touching the 16-slot decode path — it needs a fresh boot and an A/B, so it waits for a
  window where this serve is not the owner's production endpoint. Forensics: `~/benchmarks/knapcio-tp4-20261022/REPORT.md`.
- **The dense FP8 GEMM backend is declared by the recipe, not substituted by the image — boot-gated.**
  Recorded 2026-10-22 and left unfixed then because the serve was live: the boot log carried
  `DSV41_MXFP8_BACKEND=b12x requires --fp8-gemm-backend flashinfer_cutlass; effective value
  'auto (omitted)' replaced`. b12x **is** active and the value the engine ran with was
  `flashinfer_cutlass` either way, but it was *stamped in* by `boot.py` and declared by nobody, so
  anyone reading `--fp8-gemm-backend` as "unset" mis-diagnoses prefill GEMM behaviour. The recipe now
  spells `--fp8-gemm-backend flashinfer_cutlass` in `command:` and the launcher forwards it into
  `EXTRA_SGLANG_ARGS`. The arg still cannot win the *order* — `required_sglang_args()`
  (`boot.py:264-287`, called at `:376` @ `27616bec`) strips every `--fp8-gemm-backend` from the extras
  and appends its own last — so the repair is that the value re-emitted as the last one is the value the
  recipe declared: the substitution warning cannot fire, and if the image's `DSV41_MXFP8_BACKEND` default
  ever goes away the declared flag, not `auto`, is what reaches the engine. Reproduced offline against
  `boot.py` @ `27616bec`: the declared extras yield exactly one `--fp8-gemm-backend flashinfer_cutlass`
  with no warning under both `DSV41_MXFP8_BACKEND=b12x` and `=off`, while the pre-change extras yield the
  warning above. **Acceptance is UNVERIFIED until a quartet boot** (`.30`–`.33` were fenced for workloads —
  superseded: the `#4` fence lifted 2026-10-23 and `.30` is a full cluster member, owner 2026-10-24):
  it must show `[moe_b12x_next] armed`, a `server_args=` dump naming `fp8_gemm_backend='flashinfer_cutlass'`,
  **no** `WARNING: DSV41_MXFP8_BACKEND=` line, and `launch.json`'s `args` carrying exactly one
  `--fp8-gemm-backend flashinfer_cutlass`.
- **The other MXFP8 dense kernel SM121 has is not a prefill win, and it moves the answer.**
  `DSV41_MXFP8_BACKEND=cudnn` (route line `… routed to FlashInfer backend 'cudnn'`, 0 `rejected N=`),
  measured 2026-11-19 on this recipe as a same-window two-boot A/B against the shipped b12x boot,
  identical `server_args` (`tp 4 / ep 1 / chunked_prefill_size 16384`): pp2048 c1 **4,040.9 → 3,791.2**
  tok/s (−6.2 %, client TTFT ÷ prompt tokens, engine per-batch agrees −7.8 %), pp256k c1
  **2,221.9 → 2,424.2** (+9.1 %), pp998k c1 **2,279.6 → 1,790.5** (−21.5 %). **The two rungs are n=1:
  direction, not magnitude** — neither is admissible throughput evidence on its own.
  The verdict is "keep b12x" for correctness, not for speed: greedy text at `temperature 0` **differs**
  across the swap on a fixed four-prompt capture, sha256 `5c6ba7cd8fdf8405eee23d1e5fcbb67313a5ed1873d61fabf73aa2e3a9ebacfb`
  → `b1941545ee131e272a917297429ab581a94debfa660eea51f2035c809e39a089`, while the easy battery is
  **19/19 on both boots** — a different arithmetic route (cudnn's bf16 reduction order), not a capability
  change, and inadmissible for serving without a determinism story. Microbenchmark supporting that the
  route *has* GEMM headroom the end-to-end number does not show: at 16,384 rows cudnn is 1.5×
  (5120²) to 3.4× (15360×5120) faster than b12x, and 1.7× slower at the M=6 decode shape b12x was chosen
  for; `cute-dsl` is absent on SM121 (`is_backend_supported('cute-dsl', 121) = False`, cutlass and cudnn
  true), so b12x/cutlass/cudnn are the whole menu. Receipts `~/benchmarks/prefill-cudnn-20261119/`
  (README, gate lines, cells, `hash.diff`).
- **Any recipe *default* can be overridden with `-o`** (e.g. `-o max_model_len=…`); the
  launcher's flags are applied after `RECIPE_ENV`, so the recipe/CLI wins for every value it
  takes a flag for. `boot.py` asserts `4096 ≤ CONTEXT_LENGTH ≤ 1048576`. A value that exists only
  as a `RECIPE_ENV` entry has **no** `-o` path (`env.` keys are clobbered) — that is why γ is a
  `defaults` key with a launcher flag.

### A healthy boot

Cold boot to ready is **~9 minutes**; a first cold boot additionally packs the
Engram in the background and serves from the checkpoint (the next boot uses the
packed shards). The server is up when these appear in the serve log, in order:

1. `[dsv41-sglang-overlay] overlay gate OK`, and a launcher line naming
   `NNODES=4 NODE_RANK=<r>` — **the rank must differ per node**.
2. The launcher's checkpoint line — `launcher: resolved checkpoint … at pinned
   revision <sha> -> …/snapshots/<sha>` on the repo-id path, or `launcher: MODEL_ID
   is an on-disk checkpoint dir; serving …/snapshots/<sha>` on the prepared path.
   `<sha>` must be the recipe's `model_revision` (the launcher refuses anything
   else). `launch.json` is **not** evidence.
3. `Exact nvme Engram layer=… rows=[a,b)` — the row range must **differ per rank**;
   identical ranges mean the staging is wrong.
4. `[moe_b12x_next] armed` — the routed MoE is on the b12x_next kernel.
5. `Mean acceptance length > 1` on `Decode batch` lines — a boot that serves but
   accepts nothing is a failure, not a win.
6. `Structured output, tool round trip and full-budget native vision passed.` —
   the image's own smoke test, which includes a native image-input check.

### License

The image's Dockerfile carries `SPDX-License-Identifier: Apache-2.0`; the overlay
mod `recipes/ds4/mods/dsv41-sglang-overlay` is **AGPL-3.0-or-later**. The upstream launcher,
adapters and b12x kernels are retained under their upstream licenses (knapcio's
repo, itself a downstream of MiaAI-Lab's).

### Launch caveats

- **Not a standing serve.** Launch only on nodes verified idle
  (`docker ps -q | wc -l` = 0) and stop it by recipe name when done.
- **The mod resolves from the node's registry git clone**, not the synced working
  tree — the mod must be committed and pushed before a launch sees new code.
  `sparkrun recipe validate` does **not** check mod existence; only a real launch
  (or `-n`) surfaces a resolution failure.
- **Pool era: the `$PWD/.local/sparkrun-home` override fails for single-node boots too, not only
  quartet ds4 boots** — measured 2026-10-26, Sol-2B GGUF on `.35`: bare `-H` under the override dies
  in 10 s with `Error: launch_inference failed: prepared model is not visible through the workload
  mounts` (the anonymous cluster's model fan-out no longer lands the prepared snapshot in the node's
  workload mounts); the working form is the head's real `HOME` plus `--cluster WOPR -H <rail-IP>`,
  which skips fan-out and reads the shared pool cache. Keep the override for `recipe validate`.
- `readiness.port_timeout_s: 7200` / `health_timeout_s: 3600` are deliberately
  generous — a cold boot reads/packs a 510 GB checkpoint.
- `sparkrun recipe validate --strict` fails this recipe with
  `model_revision is pinned to '<sha>', but command: never passes it`: a **false positive** for
  this shim lane, where the launcher receives a prepared snapshot path through `{model}` and the
  engine never resolves a ref. See `attic/ds4/AGENTS.md` §5. (Re-measured 2026-10-15: the
  sibling TP=2 tensorfold arm is the opposite case — it carries no `model_revision` at all, which
  no validator setting flags; registered as an open item.)
- **The radix/prefix cache did not hit on this lane** (measured 2026-10-06):
  back-to-back requests with identical prompts still logged `#cached-token: 0`.
  Treat "warm/reused context is near-instant" as **unproven here**.
- **Single-stream prose speed is bounded by DSpark acceptance** (~3 tokens/step on
  prose, ~6 on code); batch C4–C16 recovers aggregate throughput. Check `Mean
  acceptance length > 1` to confirm speculation is working.
- **Greedy text equality is not a prefill-correctness gate.** ~70k-token cold
  prompts diverge run to run (non-associative FP reductions across TP); verify
  with semantic/needle batteries, not exact string equality.

## deepseek-v4.1-flash-1214-flare-tp4-1m-weightless (desktop-full host arm)

| | |
|:--|:--|
| Recipe | `recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` |
| Runtime | `flare-glp` — `plugins/flare_glp_runtime.py`: stock Hyperflare `flare` behind the Rust `flare-glp-proxy` model-alias proxy |
| Plugin | Out-of-tree; [install and enable it](FLARE-GLP-PLUGIN-INSTALL.md) on the host that runs sparkrun before the first boot |
| Model | [`deepseek-ai/DeepSeek-V4.1-Flash-1214`](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214) at `1589ebaa…` for runtime-cache identity; serves the published `littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless` TP=4 GLP core at `9a52ea6d…` |
| Second name | `deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless`, the same loaded core with the GLP-L40 spec-v3 vector (layers 1-30) applied per request at `steering_scale=1.0` |
| Topology | TP=4, four GB10 nodes, one rank per node, switched ConnectX-7 RoCEv2 |
| Context / concurrency | 1,048,576-token scheduler ceiling; `max_num_seqs: 16` and `kv_cache_limit: 8388608` (nominally 65,536 KV pages; desktop-full host safe default) |
| Engram | disk-backed table, `embedding_table_cache_size: 16GiB`, resident scales (`1.4 GiB` host RAM per rank), one worker |
| Image | `ghcr.io/littlecedar/littlecedar-flare@sha256:36caded5f9b72a9662e49fd84bf77dc889415dc1c59831c4d8004017ea190f17` — digest-pinned public arm64 serving image from [`flare-glp/pin.json`](../../flare-glp/pin.json) (Hyperflare-Inference v0.7.10 prep `1e4df717` + `flare-glp-proxy` request logging and `no_log_path`) |
| Tags | `fast`, `large_context`, `lcg_favorite`, `reasoning`, `agent`, `vision`, `tools`, `uncensored` |
| License | MIT for the DeepSeek-V4.1-Flash-1214 base, the littlecedar core, and the msuiche GLP-L40 vector (vector repo HF-gated `auto`); provenance in LITTLECEDAR-HYPERFLARE-GLP.md |
| Status | **Shipped desktop-full host arm** (`🌲 lcg_favorite`). |

The GLP-L40 vector is a cyber-refusal ablation, not a general uncensored model, and its Hugging Face repo is `gated: auto`, so a cache miss requires an accepted Hugging Face token.

**What it serves.** One prepared TP=4 Flare core under two model names: stock
`deepseek-ai/DeepSeek-V4.1-Flash-1214` (`steering_scale=0.0`) and
GLP-steered `deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless`
(`steering_scale=1.0`, GLP-L40 spec-v3 vector, layers 1-30), with PrefixHistory
cache isolation by `core_parameters`.

**Defaults.** `embedding_table_storage: disk`,
`embedding_table_cache_size: 16GiB`, `embedding_table_resident_scales: true`,
`embedding_table_workers: 1`, `max_num_seqs: 16`, `memory_limit: "-7.9GiB"`, and
`kv_cache_limit: 8388608` (nominally 8,388,608 tokens = 65,536 KV pages; the
desktop-full host safe default). The plugin renders
`--embedding-table-cache-size 16GiB`, `--max-concurrency 16`,
`--memory-limit=-7.9GiB`, and `--kv-cache-limit 8388608`.

**Request logging.** On by default, `flare-glp-proxy` writes plain single-line
`flare-glp-proxy: request ...` and `flare-glp-proxy: response ...` records to
stderr, which land in `/tmp/sparkrun_serve.log` and show verbatim through
`sparkrun logs <recipe>` (`-n` and `-f`). The landing record carries `rid`,
`rid_source`, `peer`, `client`, `client_source`, `trusted_peer`, sanitized
`forwarded_headers`, the path-only quoted request line, requested `model`,
`steered`, `steering_scale`, and `request_bytes`; the completion record carries
`status`, `outcome`, `streaming`, `reply_bytes`, `duration_ms`, and an optional
closed `error`. WS `/v1/responses` adds a handshake pair and one pair per
`response.create` turn with `turn=<n>` and the same `rid`. Bodies, prompts,
query strings, cookies, `Authorization`, `X-Api-Key`, and other headers are
never logged; generated request IDs are log-only. Set `request_log: false` in
recipe defaults to render `--no-request-log` without changing the image. The default
`no_log_path` list suppresses `/metrics`, `/health`, and `/v1/models`; replace it
with another list of exact URL paths to customize suppression. When
`sparkrun proxy` runs on the control host, the plugin auto-detects it and passes
the proxy node's source IP in `--trusted-proxies`; otherwise the flag is omitted
and direct requests are assumed, with untrusted forwarding headers still logged
sanitized for discrepancy checks. Format, caps, and trusted-proxy precedence
(`Forwarded` > `X-Real-IP` > `X-Client-IP` > `X-Forwarded-For`) are in
[`LITTLECEDAR-HYPERFLARE-GLP.md`](LITTLECEDAR-HYPERFLARE-GLP.md#request-logging);
the same applies to the debloat-safe sibling.

**Measured evidence.**
- Production boot at the debloat-safe configuration (2026-12-21,
  `head:~/benchmarks/flare-prod-20261221/launch.log`): all four ranks reported
  KV allocation 81,009 pages / 10,369,152 tokens (`limited by memory`) and
  minimum MemAvailable 7.213 / 7.720 / 7.700 / 7.682 GiB on .31-.34, below the
  8.1469 GiB production-floor reference; SwapFree unchanged, no OOM/restart,
  earlyoom active. This is one boot+smoke, not a steady-state throughput sweep;
  see [`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md#shipped-production-boot-2026-12-21).
- Deterministic Engram row-cache profile (8,388,608-token KV cap): 20 GiB warm
  steady hit rate 99.63%, min MemAvailable 9.18 GiB (above the 8.15 GiB
  production floor); see
  [`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md).
- Recorded dual-name routes, quality, and refusal evidence (2026-12-19,
  `rcpt-383d7f021a7c`) and the t28 row-cache sweep are in
  [`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md#quality-routes-and-refusal-evidence);
  the steered name's refusal anomalies remain recorded.
- Architecture, image/core provenance, and compatibility patches are in
  [`LITTLECEDAR-HYPERFLARE-GLP.md`](LITTLECEDAR-HYPERFLARE-GLP.md); the
  operator runbook is
  [littlecedar/hyperflare-inference docs/flare-dsv41-weightless.md](https://github.com/littlecedar/hyperflare-inference/blob/main/docs/flare-dsv41-weightless.md).

**Run it.**

```bash
sparkrun run recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml
```

## deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe (debloated production arm)

| | |
|:--|:--|
| Recipe | `recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe.yaml` |
| Runtime | `flare-glp` — same stack, pins, and mods as the `-weightless` arm; keeps 20GiB/10485760 memory defaults |
| Names | `deepseek-ai/DeepSeek-V4.1-Flash-1214` (unsteered) and `deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless` (GLP-steered) |
| Topology | TP=4, four GB10 nodes, one rank per node |
| Memory | `embedding_table_cache_size: 20GiB`, `memory_limit: "-7.9GiB"`, `kv_cache_limit: 10485760` (81,920 KV pages), `max_num_seqs: 16` |
| Status | **Production serve recipe** for hosts without the stock DGX desktop and non-serving bloat. |

The `-debloat-safe` recipe is a faithful clone of the default `-weightless`
arm except for its description, memory defaults, and this documentation. It
keeps `embedding_table_cache_size: 20GiB` and `kv_cache_limit: 10485760`
(81,920 KV pages) with `memory_limit: "-7.9GiB"` and is the production serve
for the debloated `.31`–`.34` nodes, whose measured min MemAvailable is
7.468–7.861 GiB with all 81,920 KV pages admitted. The default `-weightless`
recipe now uses the desktop-full host safe defaults (`16GiB` cache,
`kv_cache_limit: 8388608`); see
[`FLARE-ENGRAM-CACHE-PROFILE.md`](FLARE-ENGRAM-CACHE-PROFILE.md#shipped-production-boot-2026-12-21).

```bash
sparkrun run recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe.yaml
```

### Chunk-16384 promotion (published 2026-12-25)

The 2026-12-25 Step 2 ABBA compared the `sparkarena-longctx` export
(`prefill_chunk_size: 16384`, payload sha256
`30e7d8d20343c9b7ce3fe3b68d44a439bb7b11c0aebf25d6b251f3f1415321ae`,
core id `f9f4f9edb2e205ecf6dd6f2e50e4a3ae7b91fb67d95297b5cf77d512804d0aef`)
against the shipped 8,192-token core
(`23a9c5de9c35c0c2cb2a9d30f05d00c28d4740ef8d933b30c598eff2f1a9e74e`) on the
same image, quartet, and serving flags. The candidate won both pairs on cold
TTFT and prefill, with needles true, prompt tokens verified, and full 6/6
verify (`rc=0`) on every retained boot:

Operator selected `promote=publish_cutover` and published the signed revision
`ff36ca70ba088f733c220940948d35fece1ad077` on 2026-12-25 (observed HF commit
differs from `94496e4…`: `model.safetensors` is 16,717,849 bytes with LFS oid
`caf8ba7f…`, and the signed tree carries 199 files plus `.gitattributes`,
including `weights/tp4/rank-0..3` and `deployments/`). Both 1214 recipes
pinned that revision until the 2026-12-26 RoCE spin-limit publication below.

| Pair | Cold TTFT s cand/base | Prefill tok/s cand/base | Decode tok/s cand/base | KV pages cand/base | `.31` min MemAvailable cand/base |
|:--|:--|:--|:--|:--|:--|
| 1 | 83.612 / 95.584 (-12.53%) | 12523.13 / 10954.58 (+14.32%) | 82.66 / 72.16 (+14.55%) | 70,113 / 80,474 | 5.1945% / 5.6136% |
| 2 | 82.858 / 95.052 (-12.83%) | 12637.11 / 11015.91 (+14.72%) | 78.30 / 70.99 (+10.30%) | 69,859 / 80,725 | 5.1570% / 5.6244% |

Warm-same decode was +11.69% / +13.21%, warm-new +13.71% / -2.84%, and
steered decode +12.49% / +6.07%; no decode regression exceeded 5%. The
candidate boots recorded `.31` MemAvailable minima **5.1945% / 5.1570%**,
below the 5.6% warning line, and KV admission fell by roughly 10,000 pages
(`80,474/80,725` to `70,113/69,859`), below the debloat-safe recipe's nominal
81,920-page cap. Neither tradeoff is silently accepted: both remain recorded
for the operator's promote decision; no OOM or earlyoom kill occurred, and
`.32-.34` minima were 6.51-6.56%.

**Production working conditions (2026-12-25).** A separate single-boot ladder
ran on the restored production serve (job `645df5937d7c3131_9537e2697b75`,
boot `2026-12-25T20:27:06Z`, core `ff36ca70…`): one cold 1M-token stock cell,
the fixed explicit chat preheat (two non-stream `/v1/chat/completions`
requests, `max_tokens=64`, `temperature=0`; excluded from metrics), then
warm-same and warm-new 1M cells (`long-generation`, `max_tokens=768`,
`min_answer_tokens=128`, needle true on every pass). These absolute production
numbers are separate from the Step 2 candidate/base deltas above:

| Pass | Prompt tokens | TTFT s | Prefill tok/s | Decode tok/s | `.31` min MemAvailable |
|:--|--:|--:|--:|--:|--:|
| Cold | 1,047,083 | 92.2 | 11,356.65 | 65.42 | 5.672% |
| Warm-same (prefix hit) | 1,047,083 | 0.15 | 6,980,553 (prefix hit) | 72.02 | 5.695% |
| Warm-new (fresh prefix) | 1,047,085 | 79.93 | 13,099.7 | 75.60 | 5.221% |

The `.31` whole-ladder minimum was **5.221% at warm-new**, below the 5.6%
warning line but above the 4% earlyoom guard; no earlyoom kill occurred, and
`.32-.34` minima stayed 6.56-6.60%. Warm-same decode was +10.09% and warm-new
decode +15.56% over cold; warm-new prefill was +15.35% and TTFT -13.31%.
Warm-same TTFT 0.15 s and prefill 6,980,553 tok/s are prefix-cache hits; its
decode is the comparable warm number.

The winning dev core is staged at
`<node-31>:/home/red/.cache/flare-glp-prep-dsv41-step2/exports/models/deepseek-ai_2FDeepSeek-V4.1-Flash-1214/gb10-tp4-202612250526`
and in the four ranks' `runtime-cache/.../step2-dev/flare` directories. The
published signed snapshot at `ff36ca70ba088f733c220940948d35fece1ad077` is
pre-staged in the shared HF cache on all four ranks
(`/mnt/beegfs/huggingface/hub/models--littlecedar--DeepSeek-V4.1-Flash-1214-FLARE-Weightless/snapshots/ff36ca70ba088f733c220940948d35fece1ad077`,
200 files including `.gitattributes`, model sha256 `caf8ba7f…`). That snapshot
backed the 2026-12-25 promotion.

**RoCE spin-limit 60000000 publication (2026-12-26).** A re-export of the same
`sparkarena-longctx` profile with `--roce-spin-limit 60000000` (prepare image
`littlecedar-flare-prepare:dsv41-weightless-49e0afef-roce-diag`, exported cache
entry `gb10-tp4-202612260043`) was published as signed HF revision
`9a52ea6d839b2d5182b70f145ab680cea111c82b` on 2026-12-26. The HF tree has 200
files including `.gitattributes`; `model.safetensors` is 16,742,425 bytes with
LFS oid `3f96c2f1…`, and `deployments/gb10-tp4-cluster/rank-0..3/*` differ
from `ff36ca70…` while `weights/` and the Engram shards are identical. The
published snapshot is pre-staged in the shared HF cache on all four ranks
(`/mnt/beegfs/huggingface/hub/models--littlecedar--DeepSeek-V4.1-Flash-1214-FLARE-Weightless/snapshots/9a52ea6d839b2d5182b70f145ab680cea111c82b`),
and both 1214 recipes now pin `9a52ea6d…`. Export evidence, harvested from the
head to
`.scratch/cluster-receipts/.30/home/red/benchmarks/dsv41-flare-perf-20261224/step5-roce60-20261225/`
(`COMMAND.txt`, `dry-run.txt`, `export3.log`).

Export invocation used for the winning core:

```bash
recipes/ds4/export-flare-dsv41-weightless-core.sh \
  --hosts <node-31>,<node-32>,<node-33>,<node-34> \
  --rendezvous-ip <node-31 IPv4> \
  --prepare-image littlecedar-flare-prepare:dsv41-weightless-a0df39ba \
  --profile sparkarena-longctx \
  --work-root /home/red/.cache/flare-glp-prep-dsv41-step2 \
  --stage-dir /home/red/.cache/sparkrun/runtime-cache/vllm/deepseek-ai__DeepSeek-V4.1-Flash-1214-76e92077/step2-dev/flare
```

Replace the node placeholders with the quartet addresses (omitted from tracked
files by the address-hygiene guard); `latest-export.env` and `export.log` record
the literal run.

Receipts were harvested to
`.scratch/cluster-receipts/.30/home/red/benchmarks/dsv41-flare-perf-20261224/step2-chunk16384/`:
`export/evidence.json`, `export/inspect-summary.json`, `export/inspect-all.json`,
`export/export.log`, and `abba-20261225/SUMMARY.json` (per-boot `boot.json`
files beside it).

## The vendored adapter set

**What it is.** The ds4/knapcio production arm serves DeepSeek-V4.1-Flash-1017 through a third-party
stack: SGLang's `dsv4.1` branch pinned at `f80c91a4b` (2026-09-16), staged into the image at build time
(`DEEPSEEK.md:141-145`; `recipes/ds4/Dockerfile.knapcio-dsv41:20-23`), wrapped by an
adapter overlay from `knapcio/DeepSeek-V4.1-Flash-4x-DGX-Spark-TP4` (our pin `27616bec`, v2.4) that
bakes to `/opt/dsv41/adapter` on `PYTHONPATH` and installs itself through `sitecustomize.py`
(`recipes/ds4/mods/dsv41-sglang-overlay/README.md:21-25`). The adapters patch engine symbols at
import time — weight-loading, attention, collective and speculative-decode paths — and refuse to boot
on source drift (`DEEPSEEK.md:838-839`). Our registry does not carry the adapter source:
the build `COPY`s it from a knapcio clone (`recipes/ds4/Dockerfile.knapcio-dsv41:16-23`), plus one
patch we do carry locally, and the launcher mod (`recipes/ds4/mods/dsv41-sglang-overlay`) gates the
result fail-closed and applies the production environment that switches individual adapter modules on
(`launcher.py:121-313`). "Vendored" means exactly that: upstream's code, our pinned build, verified
by an in-image test suite before a boot is allowed.

**Component by component, with a verdict for each:**

- **Engram reader** (`adapter/engram_backend.py` + the compiled `row_store.so`; env
  `DSV41_PACKED_DIR`, `DSV41_CACHE_*` — `launcher.py:124,132-138`). Reads the model's Engram tables as
  packed 264-byte per-rank shards from node-local NVMe (2 × 23.6 GiB per rank packed in 57–73 s on a
  first boot — `DEEPSEEK.md:80,227`). The packed shard is an *optional acceleration* with
  an exact checkpoint fallback, and `row_store.cpp` fails closed on a range mismatch
  (`recipes/ds4/mods/dsv41-sglang-overlay/README.md:111-113`; `launcher.py:49-51`). **Verdict:
  performance convenience** — the arm boots, fits and serves correctly without it.
- **`replicated_split`** (`adapter/replicated_split.py`; `DSV41_REPLICATED_SPLIT=wqkv_a,engram.wkv`,
  `launcher.py:304`). Slices two per-layer replicated GEMMs — `wqkv_a` 1792×5120 and `engram.wkv`
  25600×6144, on all 42 layers per step — into rank-window GEMMs plus a compact RoCE column gather
  (`DEEPSEEK.md:1529-1531`). Measured state on the shipped line: every rank logs
  `split ON, window GEMMs (no pad)` with zero `split OFF` and zero `slice failed`
  (`DEEPSEEK.md:1612-1617`, receipt `~/benchmarks/tp4-pad-20261023/a1-control-node*.log`
  on the head). Upstream never isolated its same-image magnitude (`DEEPSEEK.md:1577`), so no t/s
  number is recorded for the split itself. **Verdict: performance** — it is upstream's production
  shape and we run it on, but the arm would serve without it (the fallback is the stock replicated
  GEMM plus a padded all-gather).
- **`tp3_pad`** (`adapter/tp3_pad.py`; `DSV41_TP_PAD`, adapter default on — `DEEPSEEK.md:1526-1528`).
  Pads tensors so the split probe can slice on TP degrees where the dimensions do not divide; when the
  slice fails it is the mechanism behind the fallback above. On the shipped TP=4 line the split
  succeeds and the boot logs `no pad` (`DEEPSEEK.md:1617`), so the padding path never engages. The
  2026-10-23 `DSV41_TP_PAD=0` A/B was closed **falsified and moot**: the treatment never booted (NCCL
  RDMA-registration wedge, `DEEPSEEK.md:1628-1634`) and the record's consequence is "do not ship the
  line" (`DEEPSEEK.md:1222,1625-1626`). Upstream's own production pin is `DSV41_TP_PAD: "0"`
  (`DEEPSEEK.md:1551`). **Verdict: obsolete on the TP=4-only vendored line** — a leftover of the
  upstream lineage's other topologies; it costs nothing while the split is on, and turning it off
  is one `RECIPE_ENV` line away. **Qualified 2026-10-26 (S0 evidence):** obsolete applies to our
  TP=4 vendored line only. On a stock tree the pad/selection mechanism is load-bearing for boot:
  the S0 control's stock main image rejected the checkpoint at its default MoE backend —
  `Mxfp4FlashinferCutlassMoEMethod requires hidden_size and intermediate_size_per_partition to be
  multiples of 128 (got hidden=5120, intermediate=576)` — which is precisely the divisibility case
  the vendored padding path absorbs (receipt
  `~/benchmarks/tp4-window4-20261026/s0-stock-tree-rank0-serve.log`).
- **DSpark speculative-decode adapters** (`verify_cap`, `block_verify`, `draft_main_proj_split`,
  `draft_head_fp8`, folded fence/sampling; `launcher.py:274,298-308`). Hold the shipped DSpark k=5
  configuration coherent: the confidence cap (`DSV41_VERIFY_CAP=conf:0.1`) builds a size-5 verify
  tensor that must match the checkpoint's draft block size 5, and a mismatched block size aborts all
  four ranks at decode-graph capture — measured when γ=3 was tried
  (`recipes/ds4/README.md:102-108`). **Verdict: load-bearing for the shipped configuration** — not
  for memory fit, but the shipped arm's spec-decode path aborts without the coherent pairing.
- **`fast_load`** (`adapter/fast_load.py`; `DSV41_FAST_LOAD=1`, `launcher.py:293` with the decision
  record at `:277-292`). Eager pinned weight loading: cuts engine start from 343 s to ~124 s, at the
  cost of a smaller, boot-variable KV pool (3.42M–4.36M tokens across the 2026-10-23/24 boots versus
  the stock loader's profiled 6.99M — `launcher.py:198-211`; `DEEPSEEK.md` §18.2). **Verdict:
  deliberate performance trade** (owner decision 2026-10-22), reversible with `DSV41_FAST_LOAD=0`.
- **`spec_sync_free`** (`adapter/spec_sync_free.py`; `DSV41_SPEC_SYNC_FREE=all`). Drops and merges
  the spec-decode sync broadcasts; audited bit-identical on greedy rows
  (`CUSTOM_ALL_REDUCE_SM120_EXPERIMENTS.md:123-124`). **Verdict: performance**, small —
  the whole collective family is ~1.2 % of a step on this lane (`:126-127`).
- **Anthropic-protocol / Messages-thinking / prefill-bypass hooks** (nine lines added to
  `sitecustomize.py` between knapcio `58f2321` and our pin `27616bec` —
  `DEEPSEEK.md:1554-1556`). Enable the Anthropic-protocol prefill-bypass behaviour for
  the Messages API. No throughput or latency measurement for it is recorded anywhere in the tracked
  docs. **Verdict: feature convenience, not load-bearing** — the arm would boot, fit and serve
  without it — but it is the component whose gate test fails behaviourally on candidate 3's tree
  (`test_prefill_bypass` 6F/2E — `mad-science/TODO.md` §Retry queue — window 4, Build-gate drift
  advisory), so it is what drives the re-port.
- **Build-time encoding anchor check** (`runtime/patch_encoding_dsv41.py`,
  `recipes/ds4/Dockerfile.knapcio-dsv41:78-80`). Fails the build if either pinned
  textual-placeholder anchor in SGLang's `encoding_dsv41.py` has drifted. The newer trees moved this
  file: the candidate builds had to re-derive anchor 1 because upstream dropped the
  `_validate_no_image_sp_tokens` docstring line the anchor matched
  (`attic/ds4/zz-ds4-1017-main-tree-sglang.yaml:20-22`), and candidate 5's tree dropped
  `encoding_dsv41.py` entirely, forcing the re-pin to the #41603 merge commit `620c76f2`
  (window-4 evidence: build receipts `~/benchmarks/tp4-window4-20261026/build-c{3,5}.log`;
  `mad-science/TODO.md` §Retry queue — window 4, Build-gate drift advisory). **Verdict:
  load-bearing build gate** — it is the canary that says the adapter's assumptions about the tree
  no longer hold — but it is not a runtime component.
- **Chat-template staging** sits beside the adapter set but is not part of it: the 1017 refresh ships
  no `chat_template.jinja` on purpose, and both the overlay launcher (symlink farm,
  `launcher.py:106-111`) and the stock-tree mod (`attic/ds4/mods/dsv41-chat-template-stage/run.sh:11-19`)
  stage the same file; without it a templateless checkpoint serves under SGLang's default template,
  which is the wrong output shape (`run.sh:13-15`). **Verdict: load-bearing correctness on any tree**
  — which is why the stock-tree S0 arm carries the staging mod even with no adapter at all.
- **Our one local patch, `boot.py.health-port.patch`** (`recipes/ds4/boot.py.health-port.patch`).
  Dynamic port discovery for the image HEALTHCHECK. A plain fresh-clone build silently drops it and
  yields a *different* image — measured 2026-10-14, image `dd9d1c3c…` / digest `ac9bc917…`, never to
  be pushed as `canary-roce` (`boot.py.health-port.patch:17-20`; `DEEPSEEK.md:150-159`).
  **Verdict: load-bearing** for sparkrun's boot and health lifecycle.

**Would the arm run without the adapter set? No, on no stock main tree and at neither MoE backend — measured
2026-10-26.** The S0 control boot of `attic/ds4/zz-ds4-1017-main-tree-sglang.yaml` (the stock
main tree `6563312` with the staging mod and no knapcio overlay —
`attic/ds4/zz-ds4-1017-main-tree-sglang.yaml:11-12,34-35`;
`attic/ds4/mods/dsv41-chat-template-stage/run.sh:12`; the knapcio `boot.py` is not in that image,
which is why the overlay launcher exits rc=2 there) FAILED at engine init on rank 0:
`ValueError: Mxfp4FlashinferCutlassMoEMethod requires hidden_size and
intermediate_size_per_partition to be multiples of 128 (got hidden=5120, intermediate=576)` →
child sigquit → process tree killed (receipt
`~/benchmarks/tp4-window4-20261026/s0-stock-tree-rank0-serve.log`, copied there by the recovery
holder). The checkpoint's per-partition intermediate (576 = 2304/4) violates the MXFP4-FlashInfer-Cutlass
÷128 rule — precisely the divisibility case the vendored padding path absorbs — so at the stock
default the pad/selection handling is load-bearing for boot, not a convenience. The
owner-authorized one-shot retry with `--moe-runner-backend triton` ALSO failed (2026-10-26): the
engine confirmed `moe_runner_backend=triton`, got past the ÷128 geometry check and began weight
load (108.83 GB available), then died 16 s in with an NVRM `NV_ERR_NO_MEMORY` GPU OOM — the un-fused
runner cannot materialize the fp4 experts inside the 128 GB unified GPU. So the stock main tree
(`6563312`) does NOT serve the 1017 on GB10 TP=4 at the two backends it was tried with: cutlass
rejects the geometry, triton cannot fit the memory — and that retry names an unfused runner, so it
is not evidence against `marlin`, which was never tried there; `marlin` is the lever the SM121
survey section carries, and has been measured there since (below). The corrected conclusion is a
memory-fit one as much as a geometry one:
the vendored fused/packed MoE path is load-bearing for MEMORY FIT on this checkpoint, so the adapter
set is not optional for boot in that image. Both tracebacks: cutlass
`~/benchmarks/tp4-window4-20261026/s0-stock-tree-rank0-serve.log`; the triton retry's
`s0-retry-node{1..4}-serve.log` saved beside it, its OOM in spark-d325's kernel log and the
launch-side failure in `s0-retry-launch.log` (record: `mad-science/TODO.md:749-763`; queue verdict
e84ce8d, S0 DONE NEGATIVE; any shipped-image fallback is a control-lineage change reserved to the
owner).

**Retired to `attic/ds4/` 2026-11-03, one reason: its engine was never published.** The arm's
`container: sglang-main-arm64:6563312` is a local build on the fleet only (image id `fe903216cd88`,
still resident as a tag on `.35`); no registry has it — Docker Hub's `library/sglang-main-arm64`
answers 404 and GHCR has no such package (both probed 2026-11-03). It floated without a digest, which
is also why the nightly pin sweep never resolved it: until 2026-11-03 `tools/refresh-sweep.py`
classified a tag-without-digest pin as `container-floating` **without contacting any registry** (now
it asks, and a 404 makes the pin `container-unresolvable` and gating — `tools/README.md`). Nothing published is
boot-equivalent — the only images that carry the dsv41 padding this arm needed are the knapcio
overlay images — and the question it existed to answer is closed negative (above), so the file moved
rather than gaining a pin. Restore with `git mv attic/ds4/<file> recipes/ds4/<file>`; the publish
command, if a tree-bisect wants it later, is in `attic/ds4/AGENTS.md` §"The stock-main-tree S0 arm".
Upstream knapcio (checked 2026-10-26, HEAD `aff52fa5`) carries no guard or pad for this
MoE-divisibility case on stock trees — its whole patch stack is pinned to the same `f80c91a4b`
dsv4.1 branch, where the vendored selection applies (see `DEEPSEEK.md` §19).
What the adapter set buys beyond boot remains the upstream production configuration: the RoCEnante
transport (the lane's single largest measured lever, 1.70× at C1 —
`DEEPSEEK.md:82-84`), packed-Engram boot speed, the split, fast load and the DSpark
line. What we still do not have is a same-window measurement of the shipped overlay line against
a stock-tree line — the survey was how we were about to get one.

**The gate.** The image build runs the adapter test suite as one `RUN` chain and fails the build on
any failure (`recipes/ds4/Dockerfile.knapcio-dsv41:85-110`): `test_anthropic_thinking`,
`test_prefill_bypass` (run with `DSV41_PREFILL_BYPASS_SOURCE_ROOT` pointed *into* the tree's own
`sglang/srt/managers` code and `DSV41_PREFILL_BYPASS_EXPECT=supported`),
`test_thinking_alias`, `test_max_new_tokens`, `test_loop_abort`, `test_replay_guard`,
`test_replicated_split`, `test_compact_gather`, `test_verify_cap` (with `VC_TEST_N=60000`), and
`test_spec_sync_free`. Why it exists: the adapters patch engine symbols and refuse to boot on source
drift (`DEEPSEEK.md:838-839`), and the gate is the build-time expression of that refusal
— a build whose adapter no longer matches its tree may carry a silently-wrong adapter and produce
plausible-but-wrong numbers (`mad-science/TODO.md` §Retry queue — window 4, Build-gate drift
advisory). Honest
limit: the test sources are vendored from the knapcio build context, not carried in this repo
(`recipes/ds4/Dockerfile.knapcio-dsv41:16-23`), so the gate's negative controls are not enumerable
from tracked files — the tracked record asserts they exist and directs that any gate rewrite preserve
them (`mad-science/TODO.md` §Retry queue — window 4, Build-gate drift advisory). What the gate
prevents, concretely, is the neutered-gate shortcut the owner rejected (option (b) of the trimmed
round-1 question): neutering it on a mismatched tree would ship a boot whose adapter semantics
nobody verified.

**Why the re-port costs 16–24 h.** Four work items, itemized:

1. **Re-derive each adapter patch against upstream's rewritten code** — hours, the bulk of the
   estimate. The adapters sit on specific upstream files (`sglang/srt/managers` for the bypass,
   `encoding_dsv41.py` for the placeholders). Candidate 3's tree fails `test_prefill_bypass` 6F/2E
   behaviourally — our vendored patch no longer matches that tree's code
   (`mad-science/TODO.md` §Retry queue — window 4, Build-gate drift advisory; window-4 evidence
   `~/benchmarks/tp4-window4-20261026/build-c{3,5}.log` on the head) — and main @ `ad950cdd` dropped
   `encoding_dsv41.py` entirely (same advisory). Every module must be re-read against the
   new code, re-diffed, re-patched and made to probe successfully. **~8–12 h.**
2. **Rewrite the gate's behavioural expectations to the new semantics while preserving its negative
   controls** (`mad-science/TODO.md` §Retry queue — window 4, Build-gate drift advisory) — smaller but careful: each test's assertions must
   match what the new upstream code actually does, and the deliberately-broken-input cases must still
   go red. **~2–4 h.**
3. **Rebuild and boot-verify the shipped 1017 line on the new base** — a boot-gated check, not a unit
   test: image build is ~10 min per node including the in-image tests
   (`attic/ds4/AGENTS.md:992-993`), plus push, plus a quartet TTR measured at 545.9 s warm
   (`recipes/ds4/README.md:36`). **~2–4 h** including margin for a failed attempt.
4. **Re-measure that the shipped line still hits its bars** — C1/C10 ladder, house ≥ 36/37, needle
   3/3 (the shipped bars: `recipes/ds4/README.md`; `DEEPSEEK.md` §17 carries the same
   acceptance shape and the boot-cost precedent) — one boot plus cells at ~45–60 min TTR. This is
   not bureaucracy: an adapter silently mismatched to its tree produces plausible-but-wrong
   numbers, which is exactly what the gate exists to prevent (`mad-science/TODO.md` §Retry queue —
   window 4, Build-gate drift advisory). **~2–4 h.**

Total ~16–24 h; the queue carries it as `ds4-adapter-report-gate`, estimate 20.0 h
(task `ds4-adapter-report-gate` in the archived `autofactory-temporal/docs/legacy/mad-science-queue/queue.json`). What would shorten it: merging the
adapter semantics upstream as PRs and keeping only a thin shim locally (round-2 option (b),
`mad-science/GUIDANCE.md` §5), or shrinking the patch surface the adapters touch. The survey's own
limits section already said it: "the real cost is the re-port, not the flag"
(`DEEPSEEK.md:995-997`).

**Consequence for this window.** Arms 3 and 5 are blocked behind this re-port
(the frozen board in `autofactory-temporal/docs/legacy/mad-science-queue/STATUS.md:8`;
`mad-science/TODO.md` §Retry queue — window 4, Build-gate drift
advisory; queue task `ds4-adapter-report-gate`), while
the flag-level arms (S0, 1, 2, 6) are not build-gated and run; the b12x parity boot ran, measured
~half the shipped C1, and was retired to `attic/ds4/` by owner decision 2026-10-26
(`mad-science/TODO.md` §Retry queue — window 4). Under the owner's queueing formula the re-port's
weight is its 20 h estimate minus the 6 h of candidate work it blocks (arms 3 and 5 at 3.0 h each
— queue tasks `w4-survey-arm3-indexer-scoring` / `w4-survey-arm5-trtllm-mla`), i.e. 14 h — so it
sinks well below its raw cost in the queue, and the model-priority ruling (1017 is the primary
model — `mad-science/TODO.md` §Retry queue — window 4, Priority-models ruling) keeps it ahead of
non-1017 work regardless. Note the re-port also blocks every future newer-tree build, not just
these two arms (task `ds4-adapter-report-gate`), so its true blocked-set weight grows each time
the survey wants a newer base.

## deepseek-v4.1-flash-tensorfold-tp2-1m-sglang

| | |
|:--|:--|
| Recipe | `recipes/ds4/deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml` |
| Engine | TensorFold `deepseek_v41` ([bertholomus/TensorFold](https://github.com/bertholomus/TensorFold) @ `3825f62` — the v0.6 release commit, 2026-10-18; reports `tensorfold 0.6.6`) |
| Model | [`LibertAIDAI/DeepSeek-V4.1-Flash-1017-EXL3-2.9bpw`](https://huggingface.co/LibertAIDAI/DeepSeek-V4.1-Flash-1017-EXL3-2.9bpw) — the 2026-10-17 refresh's EXL3 2.9 bpw (~196 GiB), pinned `0be63c33…` (2026-10-19). The four commits past the previous `c178a012…` pin touch only `README.md` and add a `chat_template.jinja`: every safetensors blob is unchanged, so the weights are the same bytes |
| Engram | the 1017 tables (layers 1/14, ~189 GiB) in the node's `hub/dsv41-engram` dir, **outside** the checkpoint snapshot so a refresh cannot empty it; the recipe passes `--require-engram`, so a node without them fails the launch instead of serving degraded |
| Size / fit | 385 GB |
| Topology | TP=2 — two GB10 nodes, one rank per node |
| Context | 1,048,576 tokens served (the model's full trained window, which is also the KV pool) |
| Spec decode | DSpark k=5 (in-checkpoint draft blocks) |
| Image | `ghcr.io/littlecedar/littlecedar-sglang:dsv41-tensorfold-v06@sha256:1e7a0165…` (vendored, digest-pinned; built 2026-10-21 from `Dockerfile.tensorfold-dsv41` with `--build-arg TENSORFOLD_REF=3825f62` — the arg is mandatory, see Rebuild below) |
| Tags | `fast`, `large_context`, `single_user`, `vision` |
| Measured | **v0.6 (shipped since 2026-10-21):** c1 **64.5** / c4 51.2 / c8 **52.5** / c16 **53.2** t/s (n=9: 3 boots × 3 runs) and cold prefill **2,077** t/s @ 32k / **2,073** @ 131k — `~/benchmarks/ds4-v06-ab-20261021/REPORT.md`. The control (0.6.3, `fabbe861…`) on the same interleaved run: 64.7 / 46.1 / 41.5 / 42.3 t/s, prefill 1,667 / 1,486 — the treatment's worst boot beats the control's best at c8 and c16. Upstream reports 101 code / 62 prose / 142 structured, 4 streams 112. The older 5-run `ds4-1017` 66.4 / 47.8 / 44.8 / 48.4 cells were the 0.6.3 engine (`~/benchmarks/ds4-1017-ab-interleaved-20261018/`). |
| Boot-verified | 2026-10-21, v0.6 arm: six boots, `/v1/models` = the 1017 id and `tensorfold --version` = 0.6.6 on every treatment boot; launch 80.3–80.9 s after the one-time JIT (the first v0.6 start costs 264 s building three CUDA extensions). Earlier 0.6.3 ship: TTR 62 s, vision 3/3 (`~/benchmarks/ds4-1017-ship-20261017/`). **Re-verified on the `0be63c33…` pin 2026-10-22:** TTR **590 s** — a new pin keys a new per-tree rank cache, so the boot re-converts the weights (318 s) and rebuilds the three CUDA extensions — then `/v1/models` = the 1017 id at `max_model_len` 1,048,576, `loaded in 556.8s`, DSpark accepting 13/31 drafts (17×23 → 391, thinking **and** `enable_thinking:false` both answered), overlay symlinks resolving into the new snapshot (`~/benchmarks/ds4-expin-20261022/`) |

### Rebuild

`Dockerfile.tensorfold-dsv41` has **no default `TENSORFOLD_REF`**: the two shipped images come from
different commits, so a default would silently rebuild the wrong engine. Pass the ref the image you
want is supposed to carry:

```bash
# ds4 arm (`tensorfold-v06`, sha256:d6e4c10d…) — TensorFold 0.6.6, v0.6 release commit 2026-10-18
docker build -f Dockerfile.tensorfold-dsv41 \
  --build-arg TENSORFOLD_REF=3825f62022f25e3e5cf01fa5ea708d4a93b0a9e3 \
  -t ghcr.io/littlecedar/littlecedar-sglang:dsv41-tensorfold-v06 .

# cybersec arm (`tensorfold-tp2`, sha256:fabbe861…) — TensorFold 0.6.3
docker build -f Dockerfile.tensorfold-dsv41 \
  --build-arg TENSORFOLD_REF=d5d7bb389ddf4325c1edf4a15dd1c23727040ea1 \
  -t ghcr.io/littlecedar/littlecedar-sglang:dsv41-pin-fabbe8615bb9 .
```

The build fails closed on a missing ref (`RUN test -n "${TENSORFOLD_REF}"`) and on a ref that is not
a real commit (the `git rev-parse HEAD` equality check after the checkout).

### What it serves

Chat/completions with **image input**, at the full 1M window on **two** nodes. It
trades the four-node SGLang lane's measured quality record and its ability to hold
several long-context streams at once for a lower node count and better
single-stream speed on a smaller (EXL3-quantized) checkpoint. The `runtime: sglang`
here is the shim path: sparkrun renders the command and appends its per-node
rendezvous flags, and `recipes/ds4/mods/tensorfold-dsv41-launcher` maps them onto
`tensorfold serve`.

### Run it

```bash
sparkrun run recipes/ds4/deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml
```

### Knobs a user cannot infer

- **`--context` IS the KV pool, not a per-request allowance.** TensorFold exposes
  no separate pool-size flag, so `max_model_len: 1048576` is also the whole cache
  and the largest value the recipe can carry. The engine hard-refuses anything
  larger before loading a weight (`--context 1048577` → "*exceeds this model's
  1048576-token window*"); 1,048,576 = YaRN `65536 × 16`. **Concurrency and
  per-stream context trade off:** `--parallel 4` streams share one window, one
  stream may use the whole 1M, and four coexist only up to ~250K tokens each.
- **Vision works end to end as of 2026-10-17 — images, not only the tower.** The recipe carries the
  `vision` tag, the launcher appends `--vision`, the engine loads the tower on rank 0 (+0.90 GiB)
  with all 43 VL gates, and the *served chat template* is the mod's patched copy, delivered through
  an overlay model dir (`/cache/runtime/tensorfold/model-overlay`: symlinks to the checkpoint plus a
  real `chat_template.jinja`). Until this date every `image_url` part answered **HTTP 400 from the
  template**: the engine's vision path (`families/deepseek_v41/cuda/app.py`, `DsVision.split`)
  rewrites each image part into a placeholder inside one string content, and the upstream template
  rejects a placeholder arriving that way. Receipt (3/3 solid-colour probes, text control clean):
  `attic/ds4/AGENTS.md` §12.14.1.
- **The checkpoint's own chat template is never served on this arm.** The `--vision` overlay skips any
  `chat_template.jinja` the snapshot ships (`launcher.py:263`) and writes the mod's copy as the one real
  file, so a template the pack itself starts shipping cannot take effect while `--vision` is on — and
  this recipe passes it. Proved 2026-10-22 on the `0be63c33…` pin, whose new commits add exactly such a
  file: the served template is `297be886…` (the mod's) and the snapshot's `2ed8bc33…` is absent from the
  54-entry overlay. Dropping `--vision` serves the checkpoint's own template, and gives up image input.
- **Two vision contracts the value itself does not show.** (1) The served template defaults to
  **thinking mode**, so a small `max_tokens` is spent on `reasoning_content` and `content` returns
  empty — send `chat_template_kwargs: {"enable_thinking": false}` for one-shot answers. (2)
  `--vision` is the launcher's opt-in and this recipe passes it; the cybersec TP=2 arm mounts the
  same mod and passes no flag, so its serve line stays byte-identical.
- **The 43-tensor `ffn.gate.bias_vl` VL-routing bias**, which the EXL3 pack omits, ships
  **inside `mods/tensorfold-dsv41-launcher`** as `vl_bias.safetensors`, beside the
  launcher that points `TF_DS_VISION_EXTRA` at its own directory and **fails the launch closed**
  when no `*.safetensors` is there (the engine would only warn and route image tokens with the text
  bias). A `--vision` boot missing the template refuses the launch the same way. The trial that
  proved the bias is preserved at `attic/ds4/mods/dsv41-vision-overlay/`.
- **The Engram tables live outside the checkpoint, in `hub/dsv41-engram`.** The 1017 pack ships
  none; the tables (layers 1/14, ~189 GiB) are pre-warmed per node into that standalone dir — the
  launcher's second engram home — so a revision refresh or an `hf cache` prune cannot empty them
  (the old `<snapshot>/engram/` location could, silently). `--require-engram` fails the launch when
  they are missing: the engine would otherwise only warn and serve at the card's
  PPL 1.87/6.43 → 4.16/9.06. Pre-warm with `tools/build-dsv41-engram.py` (its defaults are the 1017
  base, revision-pinned) or the unmounted `recipes/cybersec/mods/dsv41-engram-fetch`. A
  **rank-0/rank-1 Engram mismatch hangs at readiness** — every rank must have the tables before
  booting.
- **The serve line ignores request-level `temperature`/`repetition_penalty`**
  (byte-identical replies across override arms), so any future mitigation must go
  through the TensorFold launcher, not the client.
- **Distribution is by repo id, not local path.** sparkrun distributes a model by
  repo id into the node HF cache; to run across the cluster either push the repo
  (`hf upload littlecedar/…`) and point `model:` at the id, or pre-place
  `models--<org>--<name>/snapshots/<rev>` on every node.
- **The recipe sets `ulimit: memlock=-1:-1`.** The RDMA gather and NCCL over the
  CX7 fabric need registered (locked) memory; dropping it breaks the transport.
- **The readiness timeouts are generous on purpose.** A cold first boot compiles
  the CUDA extensions and writes the ~106 GiB/rank weight cache before the serve
  port opens; later boots are much shorter. `port_timeout_s: 3600`,
  `health_timeout_s: 1800`.

### License

Engine: TensorFold **Apache-2.0** (a fork of ashhart/TensorFold v0.6.3); the
`deepseek_v41` family is a clean-room re-implementation of DeepSeek's **MIT**
inference code (see the fork's `tools/dsv41/ATTRIBUTION.md`). Checkpoint: the
`Mia-AiLab/DeepSeek-V4.1-Flash-EXL3-2.9bpw` base is **MIT**. The shim mod
`recipes/ds4/mods/tensorfold-dsv41-launcher` is **AGPL-3.0-or-later**.

### Launch caveats

- **Two nodes, idle.** Boot-verified 2026-10-05 on 2× GB10: cold ~511 s
  engine-load, warm **51 s** TTR. A cold first boot compiles the CUDA extensions
  and writes the ~106 GiB/rank weight cache before the port opens.
- **Quality is measured, not assumed.** The EXL3 2.9 bpw quant scores **17/18** on
  the house hard tier — *identical* to the official-weights lane, with no
  benchmark separating the two across 11 benches / ~1,900 paired items. See
  [Quality benchmarks](#quality-benchmarks).
- **The mod must be committed and pushed** — `@littlecedar/mods/…` resolves from
  the node's registry clone, so this recipe only launches once the mod is pushed.
- Vision rides the launcher's `--vision` flag (this recipe passes it, with the 43-gate
  bias shipped in the mod); see the vision knob above.

## deepseek-v4.1-flash-1017-gsq-rco-coder-gguf-llamacpp

| | |
|:--|:--|
| Recipe | `attic/ds4/deepseek-v4.1-flash-1017-gsq-rco-coder-gguf-llamacpp.yaml` — retired by ranked conservation retirement (2026-12-21) |
| Model | [`ISTA-DASLab/DeepSeek-V4.1-Flash-1017-GSQ-RCO-Coder-GGUF`](https://huggingface.co/ISTA-DASLab/DeepSeek-V4.1-Flash-1017-GSQ-RCO-Coder-GGUF) pinned `54229d38` — card MIT (the base model's license) |
| Engine | llama.cpp `llama-server`; image `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261208@sha256:54a20333…` — the **digest is the pin**, the tag is only a readable label (the `-cu130` form has never existed in GHCR — `manifest unknown`; a first draft of this arm invented that suffix. Use the bare `upstream-b80ec40` tag). The `ghcr.io/` host is load-bearing: the bare `littlecedar/…` ref resolves to Docker Hub, which answers `no such manifest` (re-measured 2026-11-10), so the `container:` line carries it. Re-resolve by digest, and boot receipts must record both the digest and the resolved image id |
| Weights | 763.2 B params overall, 551.9 B in the transformer. 192 of 384 routed experts per layer removed by RCO; the surviving 192 keep the IQ2_XXS build's per-tensor types — 72.12 GB on disk, **1.05 bpw** against the original transformer (card's arithmetic; retained parameters average 2.06 bpw) |
| Engram | 110.60 GB, `DeepSeek-V4.1-Flash-Engram-IQ4_NL.gguf` — the Coder's shard 6, byte-identical to the unpruned release's. Two IQ4_NL lookup tables, read one row per token, memory-mapped, **not resident** |
| Vision | `mmproj-DeepSeek-V4.1-Flash-1017-BF16.gguf`, 0.97 GB, also the unpruned release's file |
| Topology | TP=1 — one GB10 node. Resident is the 72 GB transformer plus KV; the 110.60 GB Engram stays on disk |
| Card accuracy (reasoning effort 50) | SWE-bench Verified 77.00 vs base 81.20 (94.8 % retained); LiveCodeBench v6 88.57 vs 89.71 (98.7 %) |
| Status | **Booted and measured, 2026-11-10** on `.35` (task `764ef61b64791742_94bc7db00a50`): TTR 21m56s, chat `ready` + image `Red` through the arm's `mmproj`, cells c1 **4.79** / c2 **7.27** / c5 **8.53** / c10 **11.70** t/s on `/v1/chat/completions` (c5/c10 slot-limited by `parallel: 2`). Receipt `head:~/benchmarks/ds4-gsq-rco-20261110/` |

### What fits, and what is read through the fabric

Do not read this as a 182.72 GB arm. The 182.72 GB is repo bytes; the arm's resident footprint is
the **72.12 GB transformer** plus KV on one GB10, which is why it is `tp: 1`. The 110.60 GB Engram
file is `mmap`ed and read one row per token. On this fleet `/cache` is the shared BeeGFS pool, so
those reads cross the fabric, not a local NVMe. That makes the per-token Engram row read the first
thing a low decode number should be checked against — `read_bytes` per token and the pool's row-read
latency — before it is attributed to llama.cpp or to the 1-bit weights. **Measured 2026-11-10 on
`.35`: those reads did *not* cross the NIC** (≈125 KB of `rx_bytes` for the whole boot and all
cells, 0 bytes/token — the pool's local storage target plus the BeeGFS client cache served them),
so this arm still has **no measured fabric read cost**; see
[Measured](#measured-boot-gates-and-cells-2026-11-10).

### The shard-6 link (why a mod, not a step)

The five transformer shards are `IQ2_XXS/…-0000i-of-00006.gguf`, i = 1..5; the Engram file is the
sixth shard but lives at the repo root, so llama.cpp's shard discovery (it opens 2..6 beside `-m`'s
directory) needs
`IQ2_XXS/DeepSeek-V4.1-Flash-1017-GSQ-RCO-Coder-IQ2_XXS-00006-of-00006.gguf` to exist.
[`attic/ds4/mods/dsv41-engram-shard-link`](../../attic/ds4/mods/dsv41-engram-shard-link) creates it pre-exec: idempotent
`ln -sfn`, fail-closed if no Engram file is on the node, `chown -h` back to the cache owner, no
network. It also searches the pool for the identical unpruned-release copy so the common case does
not re-download 110.60 GB.

The recipe's model spec carries `:IQ2_XXS` for the same reason the mod exists: sparkrun's GGUF
resolver takes the first `.gguf` in a snapshot when no quant segment is given, and in this repo that
is the Engram table, not shard 1.

### Staged state, verified 2026-11-08

Snapshot `54229d38d5` in the shared pool (`/mnt/beegfs/huggingface/hub`, mounted as `/cache` in
the container) holds everything the arm reads, at the pinned revision:

| piece | bytes | note |
|---|---:|---|
| 5 transformer shards (`IQ2_XXS/…-00001..5-of-00006`) | 72,123,567,456 | shard 1 is the 5.8 MB preamble; shards 2–5 carry 19.8 / 19.9 / 19.7 / 12.7 GB |
| `DeepSeek-V4.1-Flash-Engram-IQ4_NL.gguf` (repo root) | **110,595,290,816** | the sixth shard's bytes, byte-identical to the unpruned release's copy |
| `mmproj-DeepSeek-V4.1-Flash-1017-BF16.gguf` | 972.2 MB | vision projector |
| `chat_template.jinja` | 18.5 KB | the lane stages it through `dsv41-chat-template-stage` |

Every snapshot entry is a symlink into `models--…/blobs`, as the pool's `hf` cache always is, so
sizes must be read with `stat -L`.

**The link mod's symlink defect — found 2026-11-08, fixed the same day.** The first version sized
the Engram with `stat -c '%s'`, which reports the *symlink* (76 B on this snapshot) rather than the
110,595,290,816 B blob, and its pool-search fallback used `find -type f`, which skips symlinked
snapshots. On this cache layout that made the mod exit **4** ("below the 90 GiB floor") with the
Engram fully staged — reproduced in a temp hub shaped like the pool's cache: `rc=4`, log `… is 18 B,
below the 96636764160 B floor`. The fix is `stat -Lc` for the floor check plus `find -L` for both
walks (shard 1 and the Engram); exit codes are unchanged, and the offline harness now covers the pool
shape (symlinked shard 1 and Engram) as well as the old regular-file one — seven cases, results
`2 / 3 / 4 / 0 / 0 / 0 / 2`, in the mod README's §Offline self-check. What the fix does *not* prove
is the real pool: the snapshot still has five `IQ2_XXS/` entries and no `00006` until a boot's
pre-exec creates it, so the arm stayed authored-not-booted for measurements until the 2026-11-10
boot created the link and served (see [Measured](#measured-boot-gates-and-cells-2026-11-10)).

### Prerequisites (both verified before the arm may claim bootability)

1. **llama.cpp ≥ b11870**, the release that added DeepSeek-V4.1 support (`74bca395`, 2026-10-25,
   "model: DSV4.1 flash" #31086). The lane's long-standing `upstream-a37cc46` image (2026-10-21) is
   **older than that floor** and cannot load the arch. The image pinned here is commit `b80ec40`
   (rebuilt 2026-12-08 on CUDA 13.5.0, past b11870) and carries `--reasoning`, `--reasoning-effort`,
   `--load-mode`, `--mmproj` and `--jinja` at `6023692` — checked in `common/arg.cpp`, not assumed
   from the tag name.
2. **The Engram shard-6 link**, which the mod above creates pre-exec. Its 2026-11-08 symlink-size
   defect is fixed (`stat -Lc`, `find -L`) and the pool-shaped harness passes; the link itself is
   still created only at boot, so the snapshot shows five `IQ2_XXS/` entries until one runs.

Both prerequisites are now boot-proven (2026-11-10): the mod created shard 6 pre-exec
(`linked … (110595290816 B)`) and the pinned loader opened the shard and served. Neither is a
blocker any more; the remaining open question is fit on a *contended* node, not arch support.

### Measured: boot, gates and cells (2026-11-10)

One boot on `.35`, `--cluster WOPR --transfer-mode local`, image digest `sha256:f2579b80…` resolving
to container image id `sha256:50359e0ae2aeaea1445663cf530395255707fa26d1a7136f107558f35e7754ef`
(task `764ef61b64791742_94bc7db00a50`; watchdog on it, `verdict=healthy`). Receipt
`head:~/benchmarks/ds4-gsq-rco-20261110/RECEIPT.md`.

**Two recipe fixes were needed, both measured and now committed.** (i) `load_mode: none` tries to
materialise the whole 110.60 GB Engram in driver memory: the first boot died at
`MemAvailable` **4.61 GiB** with earlyoom's `sending SIGTERM … "llama-server"` and dmesg
`Cannot map memory … size of 0x19bffe4 pages` (110,595,293,184 B = the Engram file); DSV4.1's
`TENSOR_READ_LAZY` Engram needs mmap, so the default is `mmap`. (ii) The `container:` ref needs the
`ghcr.io/` host (see the Engine row). TTR with `mmap` is **21m56s**, almost all of it page-fault
populate of 182.72 GB through the pool client.

| gate | measured |
|---|---|
| engine model line | `load_model: loading model '/cache/…/IQ2_XXS/…-00001-of-00006.gguf'` |
| Engram path + mmap | `/mnt/beegfs/huggingface/hub/…/snapshots/54229d38…/DeepSeek-V4.1-Flash-Engram-IQ4_NL.gguf`, blob inode `11437956068074881765`, `/proc/<pid>/maps` maps **110,595,293,184 B** of it (`r--s`), `VmLck: 0`, ready-time `VmRSS` 328 MB (lazy, not resident) |
| chat | HTTP 200, `ready` (14 tokens, 9.0 s) |
| image (`--mmproj`) | HTTP 200, `Red` for a solid-red PNG (25 tokens, 6.5 s); `/v1/models` reports `completion`+`multimodal` |
| `/props` | `n_ctx 32768`, `n_slots 2`, `chat_template_len 18400` |

Cells, 64 new tokens, temp 0, `/v1/chat/completions` — the endpoint that decodes: raw
`/v1/completions` answers `finish: stop` after **1 token** on this checkpoint (3/3 c1 and 4/4 c2
requests), so a completions ladder measures EOS, not decode.

| cell | wall | completion tokens | t/s | mean latency | note |
|---|---:|---:|---:|---:|---|
| c1 | 40.1 s | 192 | **4.79** | 13.4 s | |
| c2 | 35.2 s | 256 | **7.27** | 17.6 s | |
| c5 | 75.0 s | 640 | **8.53** | 23.9 s | **slot-limited** (`parallel: 2`) |
| c10 | 109.5 s | 1,280 | **11.70** | 33.1 s | **slot-limited** (`parallel: 2`) |

**Fabric attribution — the premise did not hold on this placement.** `.35`'s RDMA NIC moved
≈125 KB for the whole boot and all cells (`rx_bytes` 1,215,626 → 1,341,087), i.e. **0 bytes/token**:
the pool's storage target on `.35` (and/or the BeeGFS client's buffered cache) served the Engram
reads, so **no fabric read cost was measured**, and the "every decode step crosses the fabric"
expectation above is unverified on a node whose chunks are remote. What the cells do show is the
row-read path on the local target: **94.8 / 50.8 / 54.2 / 34.0 major faults per token** at
c1/c2/c5/c10, with the major-fault service rate flat at ≈370–460/s while aggregate throughput rises
with concurrency — a fault-service plateau, not a GPU-compute ceiling `[INFERENCE]` (no per-fault
latency instrument exists on BeeGFS). A single-block O_DIRECT probe of the Engram file read median
**0.193 ms** during boot and **1.584 ms** immediately after the cells — cache/local reads, not a
fabric number. Co-tenant: `.30` held two `hf download` processes on the same pool throughout and
pool free space fell 45.4 GB during the 8 minutes around the cells; session `ds4-kimi-fit` held
`.31`–`.34` but tore its quartet down before the cells. Cells are labelled pool-writer-contended,
not adjusted.

**The fleet ladder profile was attempted and is impractical for this arm.** `llama-benchy 0.4.0`,
`benchmarking/concurrency-ladder.yaml` (pp 2048, tg 128, 5 runs, 90 requests) runs at the engine's
measured prefill of **7.21–7.39 tok/s** (1,359 tokens in 188.39 s; 1,871 in 253.11 s), projecting
≈3.5 h; it was aborted after 8 minutes with no `ladder.yaml`. Guardrail: `ARM_ALLOW_FEW_SLOTS=1`
is the correct shape for these cells (c5/c10 are deliberately slot-limited), and a future
same-protocol ladder needs a smaller pp or a `parallel: 10` variant. **The arm has no `benchmarking:`
block and writes no fleet marker; its measurement path is the hand-rolled chat-cells ladder above**
(c1/c2/c5/c10, 64 new tokens, temp 0, `/v1/chat/completions`) with the raw-`/v1/completions` EOS
caveat — do not invent a profile that cannot finish.

**GPU, not CPU — and the deciding term is the Engram page path.** A third boot with the same recipe
plus a transient `-o extra_args='-lv 5'` (so llama.cpp's loader lines reach the serve log) quotes:
`common_param: device_info: - CUDA0 : NVIDIA GB10 (124608 MiB, 120003 MiB free)`,
`system_info: … CUDA : ARCHS = 1210 | USE_GRAPHS = 1 …`,
`llama_prepare_model_devices: using device CUDA0 (NVIDIA GB10)`,
`load_tensors: loading model tensors … (load_mode = mmap)` (the earlier `(load_mode = none)` block is
`common_params_fit`'s dry run), `load_tensors: offloading 39 repeating layers to GPU` +
`offloaded 41/41 layers to GPU`, layer 0…40 all `assigned to device CUDA0`,
`CPU_Mapped model buffer size = 105471.89 MiB` (the Engram) beside
`CUDA0 model buffer size = 68342.87 MiB` (the transformer), KV buffers 60/120/80 MiB.
So the cells are GPU inference; the 4.79–31.5 t/s spread across the two boots tracks the Engram
page-in rate, not CPU compute: majors/token fell **94.8/50.8/54.2/34.0 → 44.5/20.6/10.1/0.7** between
boot 2 (cold mapping) and boot 3 (warmer cache) while cells rose **4.79/7.27/8.53/11.70 →
6.42/12.10/17.77/31.54 t/s**. The 105.47 GiB mapping plus 68.34 GiB in CUDA0 exceeds the 121.7 GiB
node, so mapped pages are reclaimed and re-faulted at ~2 ms each; no fabric bytes were involved
(both boots' NIC rx ≈ 0 per token). Neither boot is a clean arm number — the pair is the state
dependence, and boot 3's c10 (0.72 majors/token) is the GPU-compute ceiling on this node.

**Production log level pinned.** `-lv 3` (INFO) now sits in `command:` before `{extra_args}`: boot
logs carry per-request `prompt eval time` / `eval time` / `total time`, slot and prompt-cache events,
and every warning/error, and no per-tensor or per-batch lines. Raise it only for an evidence boot
(`-o extra_args='-lv 5'`), never as the recipe default. Measured cost of `-lv 5`, which an evidence
boot passes as a transient override: one 64-token request added **1,194 lines / 83,306 B** (including
the prompt text
via `add_text`) against **~8 lines / ~1 KB** at the default, and the whole boot wrote 41,055 lines
vs 1,230 (`create_tensor` 3,046 vs 0, `D` lines 38,408 vs 0).

**What a successful serve can produce — a marker, unlike the Kimi arms.** `llama-server` answers
`/v1/completions` and `/v1/chat/completions` (it reads a chat template from the GGUF metadata; the
repo's `chat_template.jinja` is not auto-loaded — llama.cpp wants `--chat-template`/`--chat-template-file`),
and it answers llama-benchy's `/props` probe. So this arm **can** write `ladder.json` plus the flat
`house.yaml` marker, and `ladder: ok` is the state that closes it. The 2026-11-10 boot wrote neither:
the fleet profile was impractical at pp 2048 (above), and the measured cells live in the receipt's
own `ladder-chat.json` with a different protocol — no marker means "no fleet-protocol suite ran",
not "the arm failed". If no marker appears, read the serve log before naming a cause: engine load /
arch rejection (the b11870 floor), readiness on the Engram link, or a templateless serve answering
chat with 400 are three different failures; only the last one is the instrument gap the Kimi arms
have.



## SM121 survey arms (zz-, DeepGEMM gate cleared 2026-11-07)

**All arms in this section retired to `attic/ds4/` on 2026-11-18**, each after the boots recorded
in its own row (refusals included — an arm the engine rejected is a measured negative). Rows keep
their numbers here; the files are frozen provenance.

Trial arms on two local-only images. Neither is a ship candidate; all ride the production
environment (`DSV41_C3_EXCLUDES=1`, kernel 0.4.7 held, `--fp8-gemm-backend flashinfer_cutlass`,
DSpark k=5, 1M window).

| image | id (local, byte-identifies the artifact) | what it is |
|:--|:--|:--|
| `dsv41-sm121-dg:0.2.0` | `sha256:1778ec428bc448b4111b2170de3631d7a337da2065d83d3264d198f0fe46c76b` | `dsv41-c3-reconciled:103ad321` + DeepGEMM v0.2.0 with the SM120 paged-sparse MQA-logits kernel (nv_dev `b64107f2`) and the gate widened to majors 10 or 12. Superseded 2026-11-08 by 0.2.1; no recipe pins it. |
| `dsv41-sm121-dg:0.2.1` | `sha256:85c1ffc3e3a08742615307a94679af4f2c0a795dfd9bf4065c3a1c0009195dc7` (33,678,733,557 B) | 0.2.0 plus the two arm-5 tree gates: `arg_groups/deepseek_v4_hook.py` admits capability major 12 (GB10 is 12,1) and `arg_groups/fields/exec_.py` declares `--enable-decoder-swa-bounded-replay` with `BooleanOptionalAction`, so `--no-enable-decoder-swa-bounded-replay` parses. |

Both are built on the head from `~/builds/deepgemm-sm121/ctx/Dockerfile.sm121` (patch provenance in
`src/PROVENANCE.md`, the two tree patches in `patch_sm121_tree.py`; the build RUNs them, so an
anchor mismatch fails the build rather than shipping a half-patched tree). Local tags only, nothing
pushed, so every recipe here sets `distribution_config.containers.enabled: false`.

**Both images pass the kernel gate**: 0.2.1 re-ran `sm121_sparse_paged_ref_gate.py` on the head
2026-11-07, 8/8 cells, `calc_diff` 1.31e-05 (MXFP8) / 1.32e-05 (MXFP4) against the FP32 torch
reference, `GATE PASS`.

**Carry.** Each image is 33.7-33.9 GB and exists only on the head:

```sh
docker save dsv41-sm121-dg:<tag> | ssh red@<node> 'docker load'
```

once per node that boots a rank; then `docker image inspect -f '{{.Id}}' dsv41-sm121-dg:<tag>` on
each node must print that image's id. `survey-transfer` owns the movement — coordinate before
booting, and carry `:0.2.1` only for the arm-5 pair below.

| arm | recipe | control |
|:--|:--|:--|
| 3, indexer scoring (section 10.5) | `zz-ds4-1017-sm121-indexer-scoring.yaml` (`:0.2.1`) | the shipped `canary-roce-aff52fa5` line |
| 3, arm-5's paired control | `zz-ds4-1017-sm121-arm3-control.yaml` (`:0.2.1`, replay off) | — |
| 5, TRT-LLM sparse MLA (section 10.7) — **blocked on the FlashInfer API, not the GPU** (corrected 2026-11-10: `trtllm-gen` is SM100/103-only in every release through `v0.7.4rc2`; SM12x has its own `sparse` backend, unreachable through this fork's hardcoded `backend="trtllm-gen"` and its pre-0.7 argument shape) | `zz-ds4-1017-sm121-arm5-trtllm-mla.yaml` (`:0.2.1`, `EXTRA_SGLANG_ARGS: "--dsv4-attn-backend trtllm"`, replay off) | arm 3 **on the same digest** (`arm3-control`) — cell shape under review, 6.0 GiB guard unchanged |

All three recipes now pin `:0.2.1`, so the whole survey runs on one digest: `0.2.1` adds the two
arm-5 gates and leaves this arm's serve line unchanged (it sets neither flag). Arm 3's
**indexer-scoring** row is not arm 5's control even so: the control is `arm3-control`, which also
runs replay OFF, the state section 10.7 requires on both arms of the pair. The arm-5 pair is `arm5-trtllm-mla` vs `arm3-control`, both on `:0.2.1`, both
with decoder SWA bounded replay OFF (section 10.7's control design; the launcher turns
`SWA_BOUNDED_REPLAY=0` into `--no-enable-decoder-swa-bounded-replay`, which wins because boot.py
appends its own `--enable-...` earlier in argv). The knob must stay unset on the shipped canary:
that image's arg has no `--no-` form and would reject it.

**Marlin MoE variant (2026-11-08).** `zz-ds4-1017-sm121-arm3-control.yaml` stays byte-identical, so
its receipt stays comparable; the backend probe is its own file,
`zz-ds4-1017-sm121-arm3-control-marlin.yaml`, differing only in
`env.EXTRA_SGLANG_ARGS: "--moe-runner-backend marlin"`. A sglang-runtime `command:` spells its own
argv and has no `{extra_args}` slot, so `-o extra_args=…` reaches nothing; the launcher appends a
supplied `EXTRA_SGLANG_ARGS` verbatim to boot.py's argv (`launcher.py:479-503`) and the
`required_sglang_args()` guard strips only `--fp8-gemm-backend`. Evidence, no boot:
`sparkrun export recipe attic/ds4/zz-ds4-1017-sm121-arm3-control-marlin.yaml | grep
EXTRA_SGLANG_ARGS` prints `EXTRA_SGLANG_ARGS: --moe-runner-backend marlin`, while `sparkrun run <same
file> -H <four nodes> -n` prints the control's serve command unchanged — the flag rides container
env, not argv.

### Measurement: one command per arm

`tools/run-arm.sh` stops the serve after its own ladder, so a survey client rides the executor's
`ARM_EXTRA_CLIENT` hook (after ladder/house, before the unconditional stop; the string is evaluated
there, so `$L`, `$NODE`, `$PORT`, `$SERVED` are in scope). `tools/longctx-cell.py` is that command:
it builds a unique synthetic retrieval haystack at the requested length, plants one access code at
~50 %, sends it greedily as a streaming request, and reports median ms/step (the SSE chunk gap, one
decode step under speculative decoding), per-request and aggregate tok/s, the server's own
`usage.prompt_tokens`, the needle result, and the `--image-id` it was given. Exit `0` every cell
passed, `3` a measured cell failed a check, `1` endpoint unreachable. Every survey receipt must
carry the image id; pass it from the head so the receipt pins the artifact:

```sh
IMG=$(docker image inspect -f '{{.Id}}' dsv41-sm121-dg:<tag>)   # same id on every node
```

Arm 3 — 1M decode step plus retrieval (add `--image-id "$IMG"`):

```sh
ARM_EXTRA_CLIENT='python3 -B tools/longctx-cell.py --base-url "http://$NODE:$PORT" --model "$SERVED" --context-length 1039999 --concurrency 1 --max-tokens 128 --image-id "$IMG" --json "$L/longctx-1m.json"' \
ARM_EXTRA_TIMEOUT=3600
```

Arm 5 and its control — 128K at C5 and C10, same command for both boots:

```sh
ARM_EXTRA_CLIENT='python3 -B tools/longctx-cell.py --base-url "http://$NODE:$PORT" --model "$SERVED" --context-length 131072 --concurrency 5,10 --max-tokens 8 --image-id "$IMG" --json "$L/longctx-128k.json"'
```

Falsifiers. Arm 3: 1M ms/step does not fall by >=5 % against the control while the short ladder is
flat, or the needle stops being found. Arm 5: C5/C10 does not clear the control's range, or the
needle misses. The 1M cold prefill measured 235-270 s in window 4, so arm 3 needs the raised hook
timeout; the default 1800 s is enough for 128K.

### Boot-gate negative 2026-11-08 — the pair dies before any attention backend

The survey cannot answer its own question yet. Run on `:0.2.1` (all three arms pin it), arm 5 and its
paired control both died at engine init, in `mxfp4_flashinfer_cutlass_moe.create_weights`, so no
`--dsv4-attn-backend` comparison and no indexer measurement was ever reached:

`ValueError: Mxfp4FlashinferCutlassMoEMethod requires hidden_size and intermediate_size_per_partition
to be multiples of 128 (got hidden=5120, intermediate=576)` — in
`zz-ds4-1017-sm121-arm5-trtllm-mla`'s `launch.log` plus its reaped serve log
(`serve-reaped-sparkrun_1c0dffa45afa6e47_33f27b31bbcd_node_0.log`), and in
`zz-ds4-1017-sm121-arm3-control`'s (`serve-reaped-sparkrun_1c0dffa45afa6e47_5e7827f34c76_node_0.log`).
The 576 is the checkpoint's own 2304/TP4, the divisibility case the 2026-10-26 S0 control hit on the
stock main tree ([Launch caveats](#launch-caveats) above), so either arm boots `rc=4` with no
measurement — read such a boot as a kernel refusal, never as an MLA or indexer result.

The launcher is not the difference: both arms mount `mods/dsv41-sglang-overlay`, which names no MoE
backend, and the shipped knapcio arm mounts the same mod and serves this checkpoint at 1M. So this
is a launcher/config difference, not an engine capability gap — and it has a lever, untried.

**Where the block actually is.** This image is SGLang-based; the failing class is
`/sgl-workspace/…/sglang/srt/layers/quantization/mxfp4_flashinfer_cutlass_moe.py:66-73`, a hard
`raise ValueError` requiring hidden/intermediate multiples of 128 — nothing under `vllm/`. It is
reachable only because the dispatch is two-stage and honours `auto`:
`arg_groups/model_overrides/deepseek_v4.py:66-88` sets `moe_runner_backend = "flashinfer_mxfp4"`
when the value is `auto` and the platform is sm90/sm100/sm120, and `fp8.py:445-451` then routes
fp4 + `flashinfer_mxfp4` on sm90/sm120 to the cutlass class. **Any explicit backend value makes
that override a no-op, so the assert never executes.**

**The lever: `--moe-runner-backend marlin`.** It is a legal value in `arg_groups/choices.py:133-153`
(19 values total), and `fp8.py:436-440` routes it to `Mxfp4MarlinMoEMethod`, gated by
`check_moe_marlin_supports_layer(layer, 32, allow_tile_padding=True)`: hidden 5120 % 64 = 0,
intermediate 576 % 32 = 0, group_size 32 is allowed and tile padding applied.

**Device gate: marlin is not excluded on sm_121.** `mxfp4_marlin_moe.py:151-153` requires
`is_sm90 or is_sm120`, and the platform's `is_sm120` is `is_sm120_supported`, whose major list is
`[12]` — GB10 answers 121 // 10 = 12 (CUDA 13 ≥ 12.8). `mxfp4_marlin_moe.py:77` then rounds
intermediate 576 → 640 and leaves hidden 5120 at 5120 on non-sm90 devices, so the 128-alignment
defect is structurally removed before the kernel sees it; a grep of the whole marlin path for
`sm121|sm_121|major == 12` returns zero matches. **The trap worth naming:** the module-level
`is_sm120()` helper in `utils/common.py` is the strict `capability == (12, 0)` variant, commented as
excluding SM121/GB10 — that is not what the platform exposes, and reading it as the gate is how a
working lever gets written off. The arm's own crash proves the platform path was taken: it reached
the sm120 cutlass class. Reachability: `fp8.py:436-441` is the first branch of the MoE-method chain,
the recipe passes no `--quantization`, `is_fp4_experts=True` is proven by the engine's own
auto-detect line, and `allow_tile_padding=True` is explicit at the call site. Padding also has a
memory consequence: repacked buffers are sized on 640 (~11 % above the nominal 576), so a ceiling
computed from 576 understates the requirement.

The lane's verdict therefore moves from "needs an engine rebuild" to **"config lever,
device-allowed"**, and the boot has now been taken.

**Measured on the second 2026-11-08 boot — `sparkrun_1c0dffa45afa6e47_6f3b0212e939`, the marlin
variant `zz-ds4-1017-sm121-arm3-control-marlin.yaml` at 11:25 ET: selectable and loading, then out of
host memory.** VERIFIED that the flag reaches the engine and the marlin method is constructed:
`Init parallel ends 38.02 s`, `Load weight begin avail mem=112.08 GB`, and the ÷128 guard that ends
the flashinfer path never fires. The verification sequence is (1) the launcher receipt's
`EXTRA_SGLANG_ARGS='… --moe-runner-backend marlin'`, (2) the engine's own `server_args`
(`server_args={… 'moe_runner_backend': 'marlin', 'speculative_moe_runner_backend': 'marlin' …}`),
(3) `Load weight begin` with its memory number — and a flag is in effect at step 2, never at step 1.

**CONFIRMED on a second boot — marlin is selectable, reaches weight load, and the real (non-dummy)
loader does not fit at TP=4 on GB10.** *(The fit conclusion is narrowed 2026-11-10 below: with
`load_format: dummy` the destination fits with 25.87 GiB headroom, so the barrier is the loader's
double copy, not the model.)* `@8` printed `Init parallel ends. elapsed=35.90 s` and `Load weight begin. avail
mem=111.71 GB` with the flag in effect at the engine (`'moe_runner_backend': 'marlin'` twice in
`server_args`, plus `'speculative_moe_runner_backend': 'marlin'`, beside the launcher receipt's
`EXTRA_SGLANG_ARGS='… --moe-runner-backend marlin'`), and then the host went, not the engine: the
kernel log on `.32` shows `global_oom` taking `sglang::schedul` inside its docker cgroup at
12:57:33, `.33` the same moment taking `python3` in its own, `.31` taking `beegfs-storage` at
12:57:42, and the head losing eight `global_oom` victims at 12:59:14, ending `user@1000.service:
Main process exited, code=killed, status=9/KILL`. Two boots, the same memory signature and the same
SIGKILL path (exit 137). No throughput or accuracy number is obtainable this way, and a repeat
attempt is an operator decision: it has twice taken the whole user session down on the head.

**The mechanism is still inferred; the fit is measured.** What these boots show is weight load at
~111.7 GiB available and a host global OOM. They support "the 576→640 pad plus repack overhead does
not fit the unified pool at TP=4" without proving it — nothing here measures the repacked buffers
at ~11 % above the nominal 576. The pool's two totals, their provenance and the budget rule live in
one place,
[`attic/explore/AGENTS.md` §Kimi K3.1 Pro pruned-75 retirement](../../attic/explore/AGENTS.md#kimi-k31-pro-pruned-75-retirement-2026-11-21)
(the explore lane's fit envelope retired with that arm, 2026-11-21), so this lane does not restate a budget. Keep the two apart: treating an inferred mechanism as the
measurement is what has cost this lane its earlier attempts.

**Host-side page size is closed, and the fit negative stands (2026-11-09).** A one-shot 64 KiB-page
kernel with the `dgx-spark-memory-saver` UVM leaf-table packing — the DKMS module genuinely shadowing
the prebuilt one, `State: packing-enabled`, CUDA smoke passing on it — was measured idle on `.35` and
moves nothing that can matter: host page tables *grow*, and the package's only usable-memory lever is
a ~2 GiB `MemTotal` gain, well under 5 % of the ~107 GiB dive that killed the boot while the rank
cgroup stayed below 5.87 GB. Read it as "page size is a small usable-memory lever, not the block": the
mechanism is still inferred, and a quartet trial should spend itself on host-side driver/UVM and
staging memory across `Load weight begin`, not on page size. Receipt
`head:~/benchmarks/ds4-64k-20261109/RECEIPT.md`; register row `ds4-64k-pagesize-trial`.

**Collateral, and why the row stays blocked rather than held.** The same OOM kills the BeeGFS
services on the ranks and on the head (`beegfs-mgmtd`, `beegfs-meta` and `beegfs-storage` all
`status=9/KILL` on the head at 12:59:14; `beegfs-storage` from the rank side on `.31` and `.33`), so
one failed quartet boot can take the shared pool and the launch plumbing with it — the next boot
cannot start until those are back, which is a recovery, not a wait.

**ROOT CAUSE 2026-11-09 — the ÷128 refusal was our shim, not the image.** Everything above reads as
an image/engine limit; it is a harness defect. The overlay launcher stages a `sitecustomize.py`
(`ensure_inline_system_shim`) for images whose `serving_chat.py` calls
`chat_encoding.spec_supports_inline_system` before `chat_encoding.py` defines it. Python imports
**one** `sitecustomize`, and that staged file sits ahead of the serving adapter's own
(`/opt/dsv41/adapter/sitecustomize.py`) — where every overlay patch installs, including
`install_moe_b12x_next` under `DSV41_MOE_B12X_NEXT`. So on `:0.2.1` the adapter never ran, the stock
`Mxfp4FlashinferCutlassMoEMethod` stayed in place, and its multiples-of-128 guard fired on the
checkpoint's own 576-wide per-rank experts. The production image never showed this because its
`chat_encoding.py` defines the function, so no shim is staged and the adapter loads normally. Evidence:
the failing control boot's `launch.log` carries `launcher: inline-system shim on PYTHONPATH …` and
**zero** overlay prints; the armed SM121 receipt predates the shim (commit `7c39c02`, 2026-11-08
03:56 ET). The shim now chains to the adapter (guarded by
`tests/test_ds4_knapcio_template_overlay.py::InlineSystemShim`; `5ac799e` chained it and `6b0434d`
resolves the shadowed file from `sys.path`, so the `DSV41_ADAPTER_SITECUSTOMIZE` handoff `5ac799e`
added is gone — the proof grep is `_shadowed_sitecustomize`, 2 hits, against 0 for the old
constant), and the arms' boot gate is `[moe_b12x_next] armed` in the serve log — the same kernel
production runs.

**Measured 2026-11-09 — the arm boots on the production MoE path, and arm 3's cell is thin.**
`sparkrun_1c0dffa45afa6e47_61ab7a786592` on `:0.2.1` (`.31`/`.32`/`.33`/`.35`) carried
`[moe_b12x_next] armed: routed MoE on b12x_next a7d7d29b (W4A8, in-place repack) … tune=True`, with
**no** ÷128 `ValueError` and `/v1/models` 200 at `max_model_len` 1048576. TTR **470 s** (launch
22:46:29Z, first healthy 22:54:19Z). Load: `Load weight end. elapsed=214.72 s, quant=fp8, avail
mem=34.92 GB, mem usage=76.89 GB` from 111.82 GB at begin; draft `4.14 s`, 3.40 GB. Memory stayed
charged where the repack runs: minimum `MemAvailable` **9.28 GiB** (`.35` during the 1M prefill),
peak rank container cgroup **33.95 GB**, page tables ≤0.1 GiB, **zero** kernel `oom-kill` and
earlyoom kill lines, the 6.0 GiB stop rule never firing — against the marlin boots' ~107 GiB host
dive with rank cgroups ≤5.87 GB. Cell (retry JSON `longctx-1m.json`): prompt **1,035,623 tokens**,
TTFT **277.2 s**, needle **1/1 PASS** (`ZX81-1208`), **56.2 ms/step** median over **3 decode steps**
(6 tokens, 0.112 s, 53.57 tok/s). The exact lane command overshot first — 1,039,999 predicted,
1,072,210 counted, HTTP 400 — so it was retried with the tool's own `--chars-per-token 6.65`
(observed 6.6778); both JSONs are kept. **56.2 ms/step is a 3-step median (6 answer tokens), not a
steady-state figure** — the same applies to the 54.8 / 55.4 repeats below and to the canary's 61.1.
The steady-state cell (64 answer tokens over 37 decode steps) measures **31.8 ms/step**: see
§"Measured 2026-11-10 — arm 3 steady state and the 0.77 pair" below.
**The arm's falsifier stays OPEN, and `arm3-control` is not arm 3's control.** The survey table
above names arm 3's control as the shipped `canary-roce-aff52fa5` line
(`deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml`); that boot has never been run for this cell.
`zz-ds4-1017-sm121-arm3-control.yaml` is arm 5's paired control — arm 3's serve line on the same
digest with decoder SWA bounded replay off — and what it measured is a negative about that line,
useful for the arm-5 pair: it passed every gate and then the mandatory host guard stopped its
identical 1M cell mid-prefill (`.35` 5.68 GiB `MemAvailable`; `.33` 6.46, `.31` 7.02, `.32` 9.72
GiB, against the 6.0 GiB stop rule). The arm line itself **repeats at the identical sample length**
— **54.8** and **55.4 ms/step** over 3 steps / 6 tokens (needle pass) against this cell's 56.2,
i.e. −2.5 % / −1.4 %, reproducibility only — and `--max-tokens 512` still answered 6 tokens, so
max-tokens is not the lever to steady state. The prefill floor differed (5.68–7.02 GiB replay-off
vs 9.94–10.71 GiB arm line, same session and digest, minutes apart) and replay-off is the only
recipe-level and argv-level difference, but the engine-side flag state was **not captured** for
that boot (the guard's stop destroyed the container), so the **mechanism is unverified** — a flag
is in effect at step 2, never at step 1. Arm 3 needs its documented canary-line control run
(`arm3-control-cell-canary-line`), and a steady-state figure needs the tool lever
(`longctx-cell-decode-sample-length`). Receipt `head:~/benchmarks/sm121-arm3-control-20261109/`.

### Measured 2026-11-10 — arm 3 steady state and the 0.77 pair

Two boots on `dsv41-sm121-dg:0.2.1` (`sha256:85c1ffc3…9195dc7`), `.31`–`.34`, both pinning the
checkpoint with `DSV41_MODEL_REVISION=08c8657f…` (the launcher's repo-id branch resolves only that
key and checks every shard; it never reads `refs/main`). Receipt
`head:~/benchmarks/tp4-20261110b/e4-pair/`.

**Arm 3 (`zz-ds4-1017-sm121-indexer-scoring.yaml`), replay on, `MEM_FRACTION_STATIC=0.77`** —
`full_token` **1,997,824**, `bytes_per_full_token` 1,670.75, `available_bytes` 5.36 GB. The
steady-state cell (`--min-answer-tokens 64 --task long-generation --chars-per-token 6.65`):

```
C1 wall=412.9s prompt=[1035624] ms/step=31.8 ans=64 steps=37 tok/s=51.04 needle=1/1 err=0  PASS
```

prompt **1,035,624 tokens** (server-counted), TTFT **411.6 s**, **64 answer tokens over 37 decode
steps**, **31.8 ms/step**, **51.04 tok/s**, needle 1/1 (prefix check), zero errors, host floor
**10.87 / 12.31 / 11.52 / 11.36 GiB**, guard 6.0 GiB silent. **This replaces 56.2 as arm 3's decode
figure**: 56.2 / 54.8 / 55.4 were 3-step medians, where the first step carries the cost of the
prefill hand-off, and `--max-tokens 512` could not lengthen the sample because the engine stopped at
6 tokens. The lever, not the flag set, is what moved it. Cell artifacts: the steady sample is
`longctx-1m.out` in `head:~/benchmarks/tp4-20261110b/e4b-indexer-077-steady/`, the 0.75 C5 cell is
`c5-128k.json` + `RECEIPT.md` in `head:~/benchmarks/tp4-20261110b/arm3-control-075/`, and both 0.77
arms are in `head:~/benchmarks/tp4-20261110b/e4-pair/`.

**The 0.77 pair is a measured configuration.** Same fraction, image, checkpoint and context; the
replay flag is the only difference:

| arm | `full_token` | host floor (min rank) | 1M prompt (1,035,624 server-counted) |
|:--|--:|--:|:--|
| replay off (`arm3-control`) | **2,135,552** | **7.64 GiB** | fits (106 % margin) |
| replay on (`indexer-scoring`) | **1,997,824** | **10.87 GiB** | fits (93 % margin) |

Every 1M cell in this lane asks the tool for the same **1,039,999 requested** tokens
(`--context-length 1039999`, `--chars-per-token 6.65`); the prompt text is synthesized per boot, so
the **server-counted** `usage.prompt_tokens` differs by one across boots: **1,035,624** on the 0.77
steady cell (`e4b-indexer-077-steady/longctx-1m.out`) and **1,035,623** on the 0.75 cell
(`fit-ds4-frac75-20261110/longctx-1m-frac75.out`). The two numbers are separate measurements of
separate prompts against the same request, not a transcription of one — cite whichever boot a figure
came from, and never mix a requested count with a server count in one subtraction.

So the lane's "replay-on and 1M cannot coexist" is replaced by "they coexist at 0.77"; the earlier
trade (`replay-off` needs 0.75 for the prefill floor, replay-on needs 0.78 for the pool) was an
artefact of sampling only 0.75 and 0.78. `available_bytes` is steep near 0.75 because a 2.25 GB
fixed SWA term is subtracted before the pool is divided: 0.75 gave 2.94 GB/438,528 tokens and 0.77
gives 5.58 GB/2,135,552 (replay off).

**Five streams at 128K ran at 0.75** (`arm3-control`, cold seed, C5): wall **282.8 s**, needles
**5/5**, zero errors, floor **10.67 GiB** against the 6.0 GiB rule. `w4-survey-arm5-control-boot`'s
shape reduction is therefore unnecessary — the fraction, not the stream count, cleared the 0.78
dive (5.66/5.54 GiB). At 0.77 the same cell ran 370.7 s with 5/5 needles and floor 7.64 GiB: a
larger pool holds all five prompts instead of evicting between them, so it is slower, not faster.

**C≥2 medians are prefill-queueing, not decode.** 14,364 ms/step (C2, 0.75), 22,906 (C5, 0.75) and
82,652 (C5, 0.77) are the wait a stream's 6-token sample pays behind the other streams' prefills;
only the single-stream `--min-answer-tokens` cell reports a decode step. C3's 40.3 ms/step at 0.75
is additionally distorted — two of its three prefixes hit the radix cache from C2 (ttft 0.72 s and
1.13 s), so it is not a cold C3.

**The window itself was not exclusive.** `sparkrun-campaign.service` was restarted at 18:34:16Z and
leased two rows while the quartet lock was held: `arm3-control-marlin` (rc=4, 18:38:23Z) and
`malloc-pin-sglang` on `.30`–`.33` (rc=0 → **measured**, 18:45:41Z). The second lease is a second
measurement of `ds4-malloc-pin-ab` and the first put `GPU has an existing allocation` in front of
this session's 18:42Z launch. Register row: `campaign-ignores-declared-window`.

The boot checklist's `Mean acceptance length 1` wording
does not occur in SGLang's logs; the decode line reports `accept len: 3.12` and the metric
`sglang:spec_accept_length` 3.125, i.e. speculative decode active. Teardown 23:03:58Z read 0
containers / 0 volumes on all four ranks. Receipt
`head:~/benchmarks/sm121-b12x-20261109/RECEIPT.md`.

**Arm 5 refused by hardware, and the paired control's cell shape is infeasible under the host guard
(2026-11-10).** `zz-ds4-1017-sm121-arm5-trtllm-mla.yaml` (`:0.2.1`,
`sha256:85c1ffc3…9195dc7`) armed the production MoE path and loaded in 131.15 s, then the decode
dispatch refused the device: `ValueError: backend='trtllm-gen' requires SM100/SM103, got SM121` at
`flashinfer/mla/_core.py:1061` via `sglang …/deepseek_v4_trtllm_backend.py:354` — flag admitted at
the arg layer (`server_args dsv4_attn_backend='trtllm'`), refused by the installed FlashInfer's
capability gate, `kill_process_tree` exiting all four ranks before readiness. **The arm's verdict is
the library, not the hardware** (corrected 2026-11-10 by desk audit; the gate text is identical at
`flashinfer/mla/_core.py:1062` of tag `v0.6.18`): `trtllm-gen` is refused on SM12x in every release
through `v0.7.4rc2` (`:1241-1244`), because SM12x has a *different* backend — `is_sm120_family = cc in
((12, 0), (12, 1))` and `"auto"` resolves to `"sparse"` (`:1226-1255`, present since `v0.7.0` at
`:1341`) — whose kernel ships as `flashinfer_jit_cache_sm121a-0.7.3+cu130/…/sparse_mla_sm120.so`.
Three things, all in the fork, keep this arm off it: `deepseek_v4_trtllm_backend.py:366,506` hardcode
`backend="trtllm-gen"`; the 0.7.x SM12x call surface splits the pools (`swa_kv_cache` +
`swa_topk_lens`, compressed via `extra_sparse_indices`/`extra_sparse_topk_lens`) where the fork passes
one `sparse_indices`/`sparse_topk_lens` pair; and the fork's
`_fi_core._get_trtllm_gen_multi_ctas_kv_counter_buffer` monkeypatch target (`:102`) no longer exists
in 0.7.3. **So the unlock is an ABI migration of those two call sites onto `kv_cache_format` /
`swa_topk_lens` + `extra_*`, not a flag and not a two-token edit**, and no local image can boot it
tonight: every image carrying the knapcio adapter (`:0.2.1`, `canary-roce-aff52fa5`,
`canary-roce-20261022`, `c3-reconciled`, `pin-fabbe8615bb9`) is FlashInfer 0.6.18, and the only image
with 0.7.3 (`lmsysorg/sglang:nightly-dev-cu13-20261110-4a5c6b8f`) has no `/opt/dsv41`. The lane's
indexer-gate restore (`sglang#49182`, 2026-11-08) is the same stale-gate family, already fixed there.
**`fi073` image built the same day — both halves on one digest, still short of a decode.**
`dsv41-sm121-dg:0.2.1-fi073` (`sha256:7752ccd687be0cf618942f617f2aeafd0d69d56211160431131fe929da098571`,
35.1 GB, built on `.35` from `recipes/ds4/Dockerfile.dsv41-fi073`) layers flashinfer_python 0.7.3, the
jit-cache shim and the `sm121a` provider (all sha256-pinned by URL) over `:0.2.1`, then applies the
five deltas above with `recipes/ds4/patch_dsv41_fi073.py` (every anchor asserted once, so a tree move
fails the build). GPU-less rungs measured inside the built image: `flashinfer.__version__` `0.7.3`,
`supported_sparse_mla_sm120_configs()['dsv3_2'].supports_decode(num_heads=16, topk=2048,
page_block_size=64)` `True`, provider `sm121a` 589 modules including `sparse_mla_sm120` (`.so` where
the provider manifest says), and the patched backend module imports. **That digest is not a bootable
arm:** the 0.7.3 route `_trtllm_batch_decode_sparse_mla_dsv4_sm120` (`_core.py:1262`) also requires a
BF16 query (`:1304-1306`) and a packed `uint8` KV cache at 528/584-byte rows, or a dense BF16 cache
(`:1384-1400`); the built tree hands it FP8 queries and the fork's 512 B/token footerless uniform
pool, so its first attention call raises `ValueError`. Deltas 4 (BF16 query) and 5 (528-byte
`fp8_dsv41_inline` KV) are now implemented in the patch script and dry-run against the extracted
`:0.2.1` tree (all five patched files `py_compile`), and the tag was **rebuilt** on 2026-11-10
(`sha256:1d47404119c18e20549ba5f3ad81fbf01d80e63e5f152361adf9f3f4811e5ae6`, 35,143,615,166 B; every
GPU-less gate passed in the build, nothing booted); the write-up and the evidence classes are in
`SM121-SPARSE-MLA-PORT.md` §"Implementation status". Probe recipe `zz-ds4-1017-sm121-arm5-fi073.yaml` (arm 5's contract and env
pin, control still `arm3-control` on `:0.2.1`) is the measurement: `/health` 200 is not port
success, and only the canary answer comparison catches a wrong-logits port. Carry the image to each
booting rank with the `docker save | ssh 'docker load'` command above and check its id there before
arming it.

**Draft-path delta (2026-11-11) — two draft-only sites, rebuilt, not yet booted.** The five-delta
image's last boot (2026-11-11T01:50Z, `-o env.CUDA_GRAPH_MAX_BS_DECODE=10`, autotuner off) cleared
the 96-row envelope and died at t≈245 s in the port's own assert, `AssertionError: SM12x sparse MLA
needs a BF16 query, got torch.float8_e4m3fn` (`deepseek_v4_trtllm_backend.py:361`, reached from
`dspark_worker_v2.py:515 init_cuda_graphs` → `deepseek_v4_dspark.py:760`). Both missing pieces sit in
`deepseek_v4_dspark.py`, which the model-side delta never touched: the draft attention forward
allocates a second FP8 Q buffer (now BF16 under `is_sm120_supported()`), and its 192-column
window+block table (`ceil_align(128 + 5, 64)`) would then hit the port's fail-closed "no combined
length" branch at `deepseek_v4_trtllm_backend.py:374`; that branch is now the faithful port of the
packed branch it replaced — the table goes whole as the SWA segment (every entry is SWA storage,
`compress_ratio == 0`) and the split stays gated on `compress_ratio != 0`. Rebuilt
`dsv41-sm121-dg:0.2.1-fi073c`
(`sha256:3f33790c79ba753042094784e68873cefaeeb30c3c37ecd1a4c37d696f472946`, 35,143,722,364 B) on
`.35`; gates: anchors, `py_compile` of six files, backend import, and in-image
`supported_sparse_mla_sm120_configs()['dsv4_1_inline'].supports_decode(num_heads=16, topk=192,
page_block_size=256, num_tokens=60)` `True` with `192 in _DECODE_DSV4_TOPKS`. The target decode call
block is byte-identical to the five-delta image's (fi073b → fi073c diff: only the draft branch and
the split condition). Numerics unmeasured; the draft path's numbers are the risk.

**Canary boot 2026-11-11 — the KV/query ABI passes, the boot blocks in FlashInfer autotune, so there
is no port verdict either way.** The five-delta image (`sha256:1d47404119…`, 35,143,615,166 B) was
carried over the `192.168.0.x` rail to `.31`/`.32`/`.33` (`.34` excluded: local tag, no `RepoDigests`)
and booted as a quartet with `.35`, under `boot-watchdog` with `--rank` for all three peers and
`--stall 600` (`unprobeable=0` on every line). **VERIFIED:** the engine selects the ported route —
`DeepSeek V4 attention: trtllm backend enabled (uniform-FP8 KV pool, decode + sparse prefill)`, the
528-byte pool line, and `Using DeepseekV4TrtllmAttnBackend` for target and draft — and **no
`ValueError`, traceback or patch assert appears in its 230 log lines**, i.e. the predicted first-call
rejection (BF16 query, packed 528-byte caches) does not happen. **The boot then sits in
`FlashInfer autotune` for ~28 min** (dummy forward at a frozen log line, GPU 96 %, no tactic cache
written) and was stopped by literal id; `ctns=0` and 0 volumes on all four ranks after. Not measured:
the canary answer, the easy-tier battery, throughput, and any host floor (no sampler summary).
Autotune *is* skippable — this paragraph's first version said otherwise and is corrected here:
`flashinfer_autotune.py:59-63` returns False when `get_exec().kernel.disable_flashinfer_autotune` is
set, a real ServerArgs field (`arg_groups/fields/exec_.py:301`), so `--disable-flashinfer-autotune`
skips the dummy forward entirely. The registry's other `--no-enable-flashinfer-autotune` lines are
vLLM's flag for a different engine, which is why the first search missed this one; and
`DSV41_AUTOTUNE_KEEP=1` (the overlay launcher default) is tactic-cache *reuse* keyed by a launch
fingerprint, not a switch, so it was not a recipe defect. The next step was a diagnosis —
`SGLANG_FLASHINFER_AUTOTUNE_CACHE=0` names the fresh cache path and `py-spy` works as
`docker exec -u root` — not another blind boot.
Receipt `head:~/benchmarks/tp4-20261110b/arm5-fi073-canary/RECEIPT.md`.

**Boot C (same night) names it: the hang is a TP all_reduce in the autotune dummy forward, not the
tactic search.** Run with `-o env.SGLANG_FLASHINFER_AUTOTUNE_CACHE=0`, the autotune **finished** in
~10 min (log 230 → 364 lines, `Running FlashInfer autotune (cache reuse DISABLED …)` at `01:00:36`)
and then rank 0 aborted at `01:10:38` on
`WorkNCCL(SeqNum=2, OpType=ALLREDUCE, NumelIn=2, Timeout(ms)=600000) ran 600003 milliseconds before
timing out`, whose engine-side stack is
`flashinfer_autotune.py:308 → base_runner._dummy_run → deepseek_v4.py:1842 _forward_prepare →
/opt/dsv41/adapter/replicated_split.py:298 _build → dist.all_reduce` (`Fatal Python error: Aborted`).
So the search is finite and the failure is a **rank-asymmetric 2-element collective in the adapter's
lazy replicated-split rebuild**, which the repeated dummy invocations can enter on different
iterations per rank (SPECULATIVE mechanism; the timeout itself is VERIFIED). Two hypotheses die with
it: no tactic file existed on any rank before the boot, and the 0.6.18 tactic tables for this model
are empty (`["_metadata","_generation"]`), so nothing was being replayed. The ported ABI still shows
no rejection, and Boot C's host floor was **14.80 / 11.89 / 11.70 / 16.33 GiB** over 866 one-Hz
samples per rank with `ctns=0` after the stop. The next step is the adapter fix, not another boot.
Receipt `head:~/benchmarks/tp4-20261110b/arm5-fi073-bootC/RECEIPT.md`.

**Boot D disables the autotuner (the gate exists) and lands on a kernel-envelope limit.** With
`-o env.EXTRA_SGLANG_ARGS="… --disable-flashinfer-autotune"` the engine logged
`'disable_flashinfer_autotune': True`, the asymmetric `replicated_split._build` collective never ran
during a tune pass, and the real path's own split line (`… engram.wkv 25600x6144: split ON, window
GEMMs (no pad)`) prints only after its all_reduce returns — so that collective is symmetric when it
runs for real. The boot then reached CUDA-graph capture and the scheduler raised
`ValueError: SM120 sparse-MLA has no decode kernel for this shape: num_tokens=96, num_heads=16,
topk=128, d_qk=512, page_block_size=256, model_type=dsv4_1_inline, extra_topk=512 … (num_tokens <=
64)`: the 528-byte inline ABI is named correctly in that message, and what fails is the **row count
per call** — `cuda_graph_max_bs_decode 16` × 6 tokens per DSpark step = 96, above the kernel's 64-row
decode instantiations. `sparkrun` then reported the serve unhealthy at 250.0 s; `ctns=0` and 0
volumes after. No host floor for this boot (the sampler was not started on the ranks — the wrapper
copied `mem-sampler2.sh` from a directory only the head has; it is now installed on all four ranks
with a per-boot CSV name so a receipt cannot be clobbered by the next run). Next lap is a
capture-shape decision (10 × 6 = 60 rows, or split the >64-row verify calls), not a kernel patch.
Receipt `head:~/benchmarks/tp4-20261110b/arm5-fi073-bootD/RECEIPT.md`.
The paired control
(`zz-ds4-1017-sm121-arm3-control.yaml`) passed every boot gate on the same digest —
`[moe_b12x_next] armed`, no ÷128, `Load weight end 167.24 s`, `/v1/models` 200 at
`max_model_len 1048576`, `Ready` at TTR 317 s — and its 128K C5 cell was correctly stopped by the
6.0 GiB host guard at 5.54 GiB (`.35`) / 5.66 GiB (`.33`), with zero kernel `oom-kill` and zero
earlyoom lines: five concurrent 131K prefills run ~0.7 GiB from earlyoom's 4.87 GiB (4 % of
121.69 GiB) line, so the **cell shape** must change — not the guard, which is the only reason the
stop preceded victim selection; arm 3's single-stream 1M cell bottomed at 9.28 GiB. On this image
the ladder leg is unusable (the adapter's `AcceptSampling` branch calls
`dflash_utils.build_dflash_verify_target_probs`, the engine spells
`build_speculative_verify_target_probs`), so cells come from the 128K longctx tool and must gate on
boot.py's `Ready` line, never `/v1/models`, which precedes the smoke test. Neither arm produced a
cell and no delta is claimed. Receipt `head:~/benchmarks/sm121-arm5-20261109/RECEIPT.md`; register
rows `w4-survey-arm5-sm121-boot`, `w4-survey-arm5-control-boot`,
`sm121-ladder-acceptsampling-dflash`.

**Why marlin could not have been the answer anyway.** *(Superseded 2026-11-10 by the dummy boot two
paragraphs below: the destination arithmetic holds, but the dive it was written to explain is the
fractional loader's transient, not the model's footprint.)* Marlin's repack is a copy, and this loader
materialises the whole model before repacking it: `loader.py:1015` `load_weights_only` (all shards,
all layers) then `:1016` `postprocess_weights` → per-module `process_weights_after_loading`. Marlin's
own layout at TP=4 is 1.868 GiB/layer × 43 layers = **80.31 GiB** (`mxfp4_marlin_moe.py:78` rounds
576→640), and the checkpoint-layout sources for the layers not yet repacked stay live on top of it —
≈ **74.7 + 80.3 = 155 GiB** against a 121.69 GiB pool, with `expandable_segments:False`
(`launcher.py:334`) keeping freed blocks reserved. That is the measured ~107 GiB host dive with a flat
rank cgroup. b12x_next is *in-place* by construction (`moe_b12x_next.py` printer: "W4A8, in-place
repack"), which is the property marlin lacks. Page size was tested and refuted separately: page tables
are 0.008–0.021 % of that dive (`head:~/benchmarks/ds4-64k-20261109/`).

**Measured 2026-11-10, and it splits the two things this lane was conflating: the destination fits,
the loader is what dives.** A `load_format: dummy` boot of `zz-ds4-1017-sm121-arm3-control-marlin-dummy.yaml`
at `MEM_FRACTION_STATIC=0.78` on `.31`-`.34` allocated the real weight footprint with no shard reads —
`Load weight begin. avail mem=111.17 GB` → `Load weight end … avail mem=28.94 GB, mem usage=82.24 GB`,
then the DSpark draft `avail mem=26.45 GB, mem usage=2.28 GB` — and the **host trough over 256
one-Hz samples per rank was 25.87 / 27.63 / 26.86 / 27.67 GiB** `MemAvailable`. So at TP=4 the body
plus draft sit in 84.52 GB with **25.87 GiB of host headroom**: the destination is not the problem, and
the 5.31–5.70 GiB troughs that killed the serial-loader runs belong to the **fractional loader's
transient inflation**, not to the model. The 0.78 dummy then refused *after* the weights, at pool
sizing, with its own arithmetic: `The DSV4 SWA pool cap (100864 tokens, 2.25 GB) leaves no room for
the full KV pool within the available 1.69 GB` (`kv_cache_configurator.py:2390` → `pool_configurator.py:1545`).
That is a **pool-split** wall, not a host-memory wall: the static fraction buys KV budget and the
2.25 GB SWA cap consumes the margin it buys. Consequence for the marlin question: if a destination
config exists at TP=4, the only remaining barrier is the loader holding two copies (≈155 GiB above),
which narrows marlin's rejection to a **streaming loader** requirement — a code task with a named
target, not an arch verdict. Receipt `head:~/benchmarks/tp4-20261110b/marlin-dummy-078/`.

**A destination config exists at TP=4 — measured the same night** (`marlin-dummy-085`,
`MEM_FRACTION_STATIC=0.85` with `--swa-prefix-tails 64` in `EXTRA_SGLANG_ARGS`, both confirmed in the
engine's own `server_args`: `mem_fraction_static: 0.85, swa_prefix_tails: 64`). The pool sizing that
refused at 0.78 now passes: weights 82.19 GB + draft 2.28 GB, `available_bytes=9.80 GB`,
`swa_fixed=1.70 GB` (was 2.25 at the shipped 128 tails) and **`full_token=5,201,664`**. The server then
**came up and served** — `/health` 200 and `POST /v1/chat/completions` 200 with `cuda graph: True` —
and the only thing that failed was the dummy's own quality smoke: `boot.py:227` asserts the reply is
`'42'`, and random dummy weights answer gibberish, so it raised `AssertionError` and the serve exited
(the watchdog stopped it by id, `verdict=dead cause='AssertionError'`; host trough 10.14–11.41 GiB,
above the 6.0 GiB rule). So the barrier named above is now the *only* barrier: **marlin at TP=4 needs a
loader that does not hold the checkpoint layout and the repacked layout at once** — the destination
fits, the pool builds, the server serves. Receipts `marlin-dummy-078/` and `marlin-dummy-085/`.
Two knobs had to move together: raising the fraction alone does not clear it, because the 2.25 GB SWA
term is subtracted before the pool is divided — 0.85 with tails 128 would have refused the same way.

**A streaming loader does not lower the peak here — measured, with the mechanism.** `--load-format
runai_streamer` is accepted by this image (`runai_model_streamer` is installed; the loader's allowed
extra keys are `distributed`, `concurrency`, `memory_limit`) and engages, but its own buffer rule
refuses first: `RunaiStreamerMemoryLimitException: Memory limit supplied: 40000000000 cannot be smaller
than: 98308270592` — the 40 GB is the library's `DEFAULT_MEMORY_LIMIT_STRING`
(`runai_model_streamer/file_streamer/requests_iterator.py:14`) and the 98.3 GB is the chunk it insists on.
Given `model_loader_extra_config='{"memory_limit":110000000000}'` the load starts (`Load weight begin.
avail mem=111.50 GB`) and the host dives anyway: 1 Hz trough **4.99 / 4.77 / 5.86 / 6.98 GiB**, so the
6.0 GiB guard fired and the rank-0 scheduler died with **exit code -15** (SIGTERM from the guard, not
-9/OOM). So "stream instead of materialise" is not available through this streamer at this checkpoint
size: its minimum buffer is the same order as the double copy it was meant to avoid. Receipt
`head:~/benchmarks/tp4-20261110b/marlin-streamer-085b/`.
**And the malloc pin is not a measurable win — the 3-step gap was noise.** Re-run at `--max-tokens 48
--min-answer-tokens 32`, same ranks, same 8k retrieval cell: control C1 **42.2 ms/step over 27 steps**
(41.67 tok/s), C2 42.6 over 34; treatment C1 **43.6 ms/step over 23 steps** (47.15 tok/s), C2 36.6 over
33. Three consecutive treatment runs on the same boot span **43.6 → 33.3 → 35.0 ms/step** (23/23/19
steps), a ±15 % spread that is larger than the control-treatment gap and points in both directions
between cells. The malloc pin's A/B is therefore **unresolved at this sample size, not confirmed** —
receipts `malloc-ab32-control/`, `malloc-ab32-treatment/`. Anything claimed from a 3-step median in this
lane (including the earlier 47.5 vs 54.6) should be treated as noise.

The refusal was caught **unattended**: on that same boot `tools/boot-watchdog.py` reached
`verdict=dead cause='RuntimeError'` at `t=71 s` (two observations, `dead_candidate` at `t=59 s`),
harvested the engine log as `serve-reaped-sparkrun_1c0dffa45afa6e47_072f0842ecda_node_0.log` before
stopping task `1c0dffa45afa6e47_072f0842ecda` by literal id, and left `ctns=0` on the ranks — the
`21e5ec6` class (a container kept "Up" after its serve child died) closing in production rather than
in a repro. Witness: `watchdog-1c0dffa45afa6e47_072f0842ecda.log` in the same receipt directory.

**Correcting the record on the 2026-10-26 `triton` retry.** That retry did clear the ÷128 geometry
check and died 16 s into `Load weight begin` with NVRM `NV_ERR_NO_MEMORY` at 108.83 GB available —
an unfused-runner capacity failure, on a different image (stock main tree), with attention never
exercised. It is not evidence against `marlin`, and the lane should stop citing it as one.

Arm 3's indexer-scoring arm failed for an unrelated reason on the same digest:
`AttributeError: module 'sglang.srt.entrypoints.openai.chat_encoding' has no attribute
'spec_supports_inline_system'`, the forward-port gap the overlay launcher now shims on
`PYTHONPATH`; its next boot is what says whether indexer scoring is reachable at all.

**LIKELY — the ÷128 refusal is a limit of this stack, not of GB10.** The third-party
`github.com/christopherowen/spark-ds41f` vLLM stack (revision
`cc20ed18be1f7cbf5c6c53cdee945f7cc77d5fc5`, surveyed 2026-11-08, **not compiled or run here**)
carries `patches/tilelang/0001-sm121-block-scaled-mma.patch`: GB10 does run the SM120 warp-level
block-scaled MMA, but TileLang's NVF4 wrapper gated it on `CUTLASS_ARCH_MMA_SM120A_ENABLED`, which
CUTLASS defines only when `__CUDA_ARCH__ == 1200`, so on sm_121a every
`tl::sm120_mma_sync_blockscaled` compiled to `BPT.TRAP` instead of `OMMA.SF`;
`patches/tilelang/0003-sm120-mxfp4-block-scaled-mma.patch` then supplies a working
`mma.sync.m16n8k64.kind::mxf4nvf4` block-scaled GEMM, reported exact on sm_121a. So the 128-multiple
guard, the `flashinfer_cutlass` exclusion and the marlin padding/OOM above are properties of the
sglang image we run — a patched TileLang gives exact MXFP4 on sm_121a (LIKELY; our measured negative
on this image stands).

**Fit arithmetic for the replay-off 1M cell, and the instrument gap (2026-11-10).**
Two open ds4 items; the first is now measured, the second scoped from the tree:

- **The replay-off floor is the static reserve, and 0.75 lets the cell run — with two open deltas.**
  The control boot's 5.68 GiB `MemAvailable` floor at `.35` is what this serve line *documents* for a
  1M cold prefill: the launcher's own comment records "at 0.80 a 1M prefill left the head 2.7 GiB
  available, at 0.78 it leaves 5.7 GiB" (`launcher.py:143-149`), and `MEM_FRACTION_STATIC` is 0.78
  (`launcher.py:149`). The engine's budget is `available_bytes = available_gpu_memory −
  pre_model_load × (1 − mem_frac)` (`launcher.py:173-177`), i.e. ~1.217 GiB of non-static headroom
  per 0.01 of fraction. **Measured on `.31`–`.34` with `-o env.MEM_FRACTION_STATIC=0.75` and the
  identical single-stream 1M cell (task `…_e8cf69f365b1`, receipt
  `head:~/benchmarks/fit-ds4-frac75-20261110/`): the cell PASSES** — prompt **1,035,623** tokens,
  TTFT **565.4 s**, **1/1** needle, **44.7 ms/step** over 3 steps (6 tokens), boot line
  `full_token=1,239,040`, floor **6.14 GiB** (`.34`; `.33` 6.35, `.32` 6.74, `.31` 9.04), zero
  kernel `oom-kill`, zero earlyoom lines, guard never fired. So the line *can* carry the cell and
  the earlier "cannot run it" reading is replaced. Two deltas are **not** explained by this boot and
  decide the next lever: (i) the floor is 6.14 GiB, not the ~9.3 GiB the arithmetic predicted from
  5.68 + 3.65, and the pool came out at 1.24M tokens (the request at 84 % of it) on a different rank
  set (`.34` here, `.35` in the 0.78 control) — cross-node and cross-pool, so "0.75 buys 3.65 GiB"
  is not claimed; (ii) prefill ran **1,831 tok/s** against the shipped line's 4,090 tok/s 1M mean
  (245 s), 2.2× slower, with the 6 GiB floor and 94.6 % Engram hit rate as candidates — a same-node
  0.78 control separates them. Decode 44.7 ms/step (3-step median, like arm 3's 56.2) is likewise open.
- **Same-node 0.78 control, later the same hour (receipt `head:~/benchmarks/fit-ds4-frac78-control-20261110/`).**
  The recipe default boots (`full_token=2,809,088`, TTR 171 s) but the identical cell is stopped at
  130 s by the guard: floor **5.63 GiB** (`.34`; `.33` 6.05, `.32` 7.08, `.31` 6.66) against 0.75's
  **6.14** on the same ranks. So 0.75 buys **+0.51 GiB** of floor, not the 3.65 the gross headroom
  term suggests: the fast-loader pool shrinks 2,809,088 → 1,239,040 tokens (≈2.6 GB more KV at 0.78)
  and hands most of the headroom back. `MEM_FRACTION_STATIC` is a **trade, not a free knob** — the
  pool cut is what makes the cell runnable. The 0.78 cell produced no speed sample, so the prefill
  rate and decode deltas above stay open; arm 3's falsifier still needs arm 3's own line at 0.75.
- **The pin never reached the engine, and the launcher accepted an incomplete snapshot (2026-11-10). FIXED 2026-11-10.**
  Sparkrun's `bind_runtime_models` (`models/runtime.py:21-28`) rewrites `{model}` to the prepared
  snapshot path only when a prepared model exists on the hosts (`bindings = [prepared_model(…)]`;
  `if not any(bindings): return`); with `SKIP_PREPARE=1` and a local transfer **no prepare runs and the
  binding is a no-op**, so the launcher receives the **repo id** and took its branch 3
  (then `launcher.py:913-932`, `_resolved_models_dir`), whose first candidate was the cache's
  `refs/main` and whose completeness test was only `config.json` + `model.safetensors.index.json` —
  both present in a snapshot whose shards are still `.incomplete`. The 1017 template-refresh pull had
  moved `refs/main` to such a snapshot (`08c8657f`, 46/48 shards); the launcher printed `resolved
  checkpoint deepseek-ai/DeepSeek-V4.1-Flash-1017 -> …/snapshots/08c8657f…` and the engine got exactly
  that path (`server_args['model_path']`), so the boot died at 143 s at `engram_backend.py:114` on
  `model-00047-of-00048.safetensors`. The recipe's `model_revision: 1bae0e10…` could not save this: on
  that path the engine never saw a revision at all (validator `unpinned-model-revision`). The boot was
  made serveable with `-o env.MODEL_PATH=…/snapshots/1bae0e10…`, which `resolve_checkpoint` takes
  first (branch 1) and serves through the overlay farm. **Now:** each overlay recipe mirrors its pin
  into `env: DSV41_MODEL_REVISION`, branch 3 resolves **only** `<cache>/snapshots/<pin>` and verifies
  every shard the weight index names before serving, and both an unpinned repo id and an incomplete
  snapshot are refusals (`exit 2`, missing file named) — `refs/main` is never read. Guard:
  `tests/test_ds4_model_revision_pin.py`. **Same-fleet counter-example (2026-11-10):** the ERNIE
  TP=4 arm's stock serve line renders `--model-path <prepared> --revision 028544b2…` and the engine
  printed `Found local HF snapshot … snapshots/028544b2…; skipping download` — it opened the **pinned
  snapshot directory** directly. Our overlay path does not: the launcher receives the repo id and follows
  the cache ref. The fix direction is therefore the rendered argv, not the engine.
- **Launch hygiene: a superseded guard stops the wrong task (2026-11-10).** A `mem-guard.sh` left
  running from an earlier receipt re-reads the *new* trigger file when the same trigger path is
  reused, sees the 6.0 GiB trip, and issues `sparkrun stop` for the task id it was started with — which
  is no longer the running one. Measured: the 0.78 control's run-1 guard fired at 07:31:09Z and
  reported `Workload stopped on 6 host(s)` for a task that had already failed to boot (no foreign
  container was touched only because of the deployment-name filter). Kill superseded guards, or give
  each run its own trigger directory; **the fix is one line, so it is launch hygiene, not a register
  row.**
- **Arm 3 (replay on) at 0.75 closes the matrix and refutes the replay-speed story (2026-11-10,
  receipt `head:~/benchmarks/fit-ds4-arm3-frac75-20261110/`).** The recipe's own line boots normally
  (`MEM_FRACTION_STATIC=0.75`, pinned `MODEL_PATH`, TTR 175 s) but its pool comes out
  **`full_token` 702,208** against replay-off's 1,239,040 at the same fraction — replay costs **43 %
  of the KV pool** (≈0.9 GB). So the identical 1M cell **cannot run on this line**: the serve log says
  `Input length (1035623 tokens) exceeds the maximum allowed length (702202 tokens)`, and sglang
  answers that with **HTTP 200 and a one-token completion**, not a 4xx — a naive probe reads 2.7 s as
  a fast reply. Shorter cells on the same serve: **4,053 tok/s prefill @131K** (42.9 ms/step) and
  **3,834 @512K** (72.2 ms/step), i.e. −32 % and −26 % against the shipped TP4 rows, with the floor at
  **11.71-15.94 GiB** because the pool is small. **The 1M A/B between the flag sets is structurally
  impossible on 121.69 GiB nodes:** replay-off needs 0.75 to clear the prefill floor (6.14 GiB) and
  replay-on needs 0.78 to hold the prompt (702K < 1.04M at 0.75), and no fraction does both. So
  1,831-vs-4,090 was a **fraction/pool** effect (the 0.75 pool is 84 % filled by the 1M prompt), not a
  replay effect, and the replay line is a **line-level** −26…−32 % at equal lengths, not a decode
  claim.
- **Template A/B: the upstream 08c8657f template serves, accepts `reasoning_effort`, and does not
  regress vision (2026-11-10, receipt `head:~/benchmarks/fit-ds4-template-ab-20261110/`).** With
  `refs/main` naming `08c8657f` the launcher resolved it (no `MODEL_PATH` override needed) and
  `ensure_template_overlay` returned early: no `/cache/runtime/model-overlay` in the container, and the
  served `chat_template.jinja` is the snapshot's own **`95b7033a…`, 16,722 B** — not the mod copy
  `297be886…`, 15,691 B. Behaviour follows the file: `reasoning_effort: "minimal"` → **200** with
  `reasoning_tokens: 8` — measured on this boot, and the mod copy's rejection with
  `Invalid reasoning effort: minimal` is a **source read** of that template's `raise_exception`, not a
  measured control (nobody has booted the pin with `-o env.MODEL_PATH=<1bae0e10 snapshot>` to watch it
  return 400; that boot is what would make the pair measured on both sides). A
  `data:`-URI image → **200**, answer "Red", `image_tokens: 184` in usage — the engine's
  inline-placeholder vision path is accepted upstream, so there is **no vision regression** to report.
  Side observation: the 08c8657f body **ships no Engram shards** (`Engram shards missing rank 0/4
  (layers [1, 14]); packing in background`), so this arm booted on the checkpoint fallback path, a
  real difference from the pin that loads Engram; its pool came out 3,440,896 tokens. TTR 427 s
  (Engram packing in background), no throughput measured — the point was template identity.
- **The pin moved to `08c8657f…` (commit `363e5d4`), and the move's cost is measured.** The two snapshots
  differ by exactly one file — the upstream `chat_template.jinja`: every file present in both has the
  identical size and the 96,085-entry `model.safetensors.index.json` weight map is identical, so the move
  is a **template-only delta** and claims **no weight change**. Validated before moving (receipt
  `head:~/benchmarks/fit-ds4-rev08c8657f-validate-20261110/`): house battery **easy 19/19, hard 17/18**
  with the same sole miss as the pin's record (`hard-rev` → `nrukraps`, 37 items, `--max-tokens 4096`,
  thinking at its served default); needles **1/1 at 32K (C1), 2/2 at 32K (C2), 1/1 at 131K**; the served
  template is the snapshot's own `95b7033a…`. No ladder cell on the lane's instrument — `llama-benchy` is
  not installed on the boot host, so the 32K C1/C2 readings are `longctx-cell` decode, not the req/s
  ladder. **The cost:** 08c8657f ships no Engram shards, so the first boot on it packs **2 × 23.6 GiB per
  rank** in the background (log `Engram shards missing … packing in background`) and serves from the
  checkpoint fallback until it lands — measured **≈290 s wall, slowest rank 210 s (115 MiB/s)**; the pack
  is then cached in `/cache/runtime/engram` and every later boot arms it (`Engram shards present …
  prefetch ARMED`, measured twice). Every historical receipt predates this pin.
- **Arm 3's documented control is finally measured — the shipped line, one clean 1M cell (2026-11-10,
  receipt `head:~/benchmarks/fit-ds4-canary-1m-clean-20261110/`). The shipped recipe
  `deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml` exactly as it ships, no override: TTR **145 s**, pool
  `full_token=2,729,984`, floor **8.98-9.91 GiB**, `[moe_b12x_next]` armed, no ÷128 `ValueError`, served
  snapshot `08c8657f…`/template `95b7033a…`; the identical single-stream 1M cell gives **61.1 ms/step**
  (**3-step median**, 6 answer tokens — the same 3-step sample as 56.2/54.8/55.4, not arm 3's 37-step
  31.8) and **prefill 4,242 tok/s**, needle 1/1. Three-way with pools and floors: replay-off @0.75 = 44.7
  ms/step (3-step median; 1.24M pool, 6.14 GiB floor), replay-on @0.75 = not runnable (702K pool),
  replay-on @0.78 (arm 3's own line) = 56.2/54.8/55.4 (3-step medians; 2.01M pool),
  **shipped canary = 61.1 (3-step median; 2.73M pool, 8.98 GiB floor)**.
  instrument and the cell are the same across all four, so decode compares; the **pool/Engram/pin
  differences are the confounds**, and the pool itself moves ±0.2M between boots (2.52M / 2.61M / 2.73M
  on tonight's three shipped-line boots). **The 8 % step gap is not a licensed claim:** arm 3's
  56.2/54.8/55.4 are **2026-11-09** readings and the canary's 61.1 is 2026-11-10, on different pins
  (`1bae0e10` vs `08c8657f`), so the pair is **cross-window** and does not meet the lane's own same-window
  rule (`#36`). The numbers, pools and floors above stay as measured; a same-window re-run of arm 3's
  line beside a canary repeat is what would license a ≥2 %/≥5 % statement, and nothing smaller is
  claimed here. An earlier canary cell that reported 91.4 ms/step was discarded: the launch wrapper's own
  post-Ready cell overlapped it and the identical prompts shared a prefix cache
  (`head:~/benchmarks/fit-ds4-canary-1m-20261110/` carries the correction; **91.4 ms/step must not be
  quoted from any file**).

  **The day's four-boot matrix** (all `tools/longctx-cell.py`, one stream, 1,039,999-token prompt, 128 max
  tokens, same image id, `.31`-`.34`; the instrument and the cell match, so the decode column reads as a
  measurement — the pools, the Engram path and the window do not match, so it is a table of readings, not
  a licensed delta):

  | line | pin | window | `full_token` | decode ms/step | prefill tok/s | floor (`MemAvailable` min) | 1M cell |
  |:--|:--|:--|--:|--:|--:|--:|:--|
  | replay-off @0.75 | 1bae0e10 | 11-10 | 1,239,040 | **44.7** | 1,831 | 6.14 GiB | PASS |
  | replay-on @0.75 | 1bae0e10 | 11-10 | 702,208 | — | — | 11.71 GiB | rejected (prompt > pool) |
  | replay-on @0.78 (arm 3's line) | 1bae0e10 | **11-09** | 2,006,309 | **56.2** (3-step; 54.8/55.4) | — | not sampled | PASS |
  | replay-off @0.78 (control) | 1bae0e10 | 11-10 | 2,809,088 | — | — | 5.63 GiB | stopped at 130 s |
  | **shipped canary @0.78** | **08c8657f** | 11-10 | **2,729,984** | **61.1** (3-step) | **4,242** | 8.98 GiB | PASS |

  Read across the rows: the prefill spread (1,831 → 4,242 tok/s) tracks the pool filling, not the replay
  flag, and decode moves inversely with the pool — the smallest pool is fastest per step and closest to
  earlyoom. No row isolates one lever, and the one row from a different window (arm 3's, 11-09) cannot
  license a delta against tonight's rows; that is the state of the lane, stated rather than implied.

- **Serving now (from 2026-11-10T10:15:20Z): production knapcio on `.31`-`.34`, shipped line, pin
  `08c8657f`.** Task `sparkrun_b020d2dd178343a5_8ca88141f99d`, no override; proved from the boot: served
  snapshot `…/snapshots/08c8657f…` (launcher resolve line **and** `server_args['model_path']`), served
  template `95b7033a…`, image `ghcr.io/littlecedar/littlecedar-sglang:dsv41-canary-roce-aff52fa5@sha256:7c3cb394…` resolving to container
  image `sha256:3f448081…`, `[moe_b12x_next]` armed, zero divide-128 `ValueError`, the `Ready: API on port
  8000` line, `/v1/models` 200 with `max_model_len 1048576`, `max_total_num_tokens=2,572,800`, chat 200
  "OK" and image 200 "Red" (`image_tokens 184`), floor 10.69-16.01 GiB. Stop it with
  `sparkrun stop sparkrun_b020d2dd178343a5_8ca88141f99d`, then verify `ctns=0` on the four ranks (the
  window lock carries the same claim). Receipt `head:~/benchmarks/production-knapcio-20261110/`.
- **The ladder's missing symbol is a one-line shim, and it is register-worthy.** The adapter's
  `block_verify.py:106` calls `dflash_utils.build_dflash_verify_target_probs`, which the pinned
  engine spells `build_speculative_verify_target_probs`. Cheapest honest fix, with no vendored
  adapter edit: in the overlay launcher's adapter-`sitecustomize` installation (the same path that
  chains `ensure_inline_system_shim`), after the engine module imports, set
  `dflash_utils.build_dflash_verify_target_probs = dflash_utils.build_speculative_verify_target_probs`
  when the old name is absent. One symbol, guarded by an import-time `hasattr`, with a unit test
  asserting the alias after the shim. It needs a boot to verify (llama-benchy warm-up is the
  trigger), and a ladder cell on this image would still be confounded by the replay/pool question
  above, so the two should be sequenced, not stacked.

**No attention-compute pin is missing on our path (checked, not assumed).** Their
`VLLM_DS41_ATTENTION_COMPUTE` exists because their fork's B12X V4.1 attention tuner may pick FP8
internals (Q and P quantized, cache re-encoded, ~3 % relative error vs DeepSeek's reference) — a claim
about their vLLM fork. Our image defaults to BF16 sparse prefill: `dsv4_prefill_backend` is `auto` =
BF16 (`arg_groups/fields/exec_.py:233-242` in `:0.2.1`), and the FP8-Q path runs only when
`flashmla_sparse_q8` or `SGLANG_DSV4_Q8KV8_PREFILL` asks for it
(`layers/attention/dsv4/sparse_prefill_utils.py:51,60`), which neither the overlay launcher nor any
recipe does; the arm's own arg dump agrees (`~/benchmarks/ds4-1017-parity-20261027/armA/`, on the
head; `armA-speedbench.json:417` `"dsv4_prefill_backend": "auto"`, `:807`
`"dsv4_attn_backend": "auto"`, `:232` `"kv_cache_dtype": "fp8_e4m3"`). KV cache is the checkpoint's
native FP8 layout, not a re-encode, and the decode kernels take bf16 q
(`kernels/ops/attention/dsv4/decode_attention_sm100.py:31,119`). Needle/vision cells are therefore
not exposed by default; anything FP8 inside the decode kernel beyond that native cache stays
SPECULATIVE — not confirmed on our stack.

### Arm 5 measured end to end (2026-11-11): FlashInfer 0.7.3 sparse MLA on SM121

Seven deltas now ride `dsv41-sm121-dg:0.2.1-fi073d`
(`sha256:c684c90b41ee94b98cc263afbd4d5db2845984c9a6406023dfbd5123aadc112d`, 35,143,725,530 B),
carried and id-verified on `.31/.32/.33/.35`. The last is the prefill-envelope fix (labelled
delta 8 in `recipes/ds4/patch_dsv41_fi073.py`; the seventh the recipe header counts): 0.7.3 builds
call metadata from the tensors' own strides and refuses a column slice of the combined table as
"no matching decode instantiation" (`_sparse_mla_sm120/_prepared.py:175`), so **both prefill split
tables are row-packed with `.contiguous()`**. Decode's sliced tables are untouched — they sit inside
the decode envelope. GPU-less probe in the built image: packed tables admitted and executed at 193
and 16,384 rows, sliced ones refused, on the functional call and the wrapper's `run`.

Measured pair, one window, symmetric shaping (`MEM_FRACTION_STATIC=0.75`,
`MAX_RUNNING_REQUESTS=10`, `CUDA_GRAPH_MAX_BS_DECODE=10`, `CHUNKED_PREFILL_SIZE=16384`,
`--disable-flashinfer-autotune`, no NCCL override), arm 5 against
`zz-ds4-1017-sm121-arm3-control.yaml`:

- **Canary, greedy** (`tools/gate-37111.py` `CANARY_Q`): arm 5 **4183** (19 prompt / 3 completion
  tokens, 0.276 s); control **4183** (19/3, 1.567 s). The silent-wrong-logits falsifier — the only
  acceptance the port has — does not fire, and the answer text is identical to the flashmla route.
- **128K C5 needle**: arm 5 **309.798 s, 5/5, 0 errors**; control **333.618 s, 5/5**, identical
  prompt tokens. The arm-3 2026-11-10 reference of 282.807 s is history, not a baseline: its own
  same-window rerun measured 333.6 s, and the pool moved `full_token` 438,528 → 544,256.
- **Ladder, decode t/s mean ± sd over 5 runs**:

| concurrency | arm 5 | control | same-window delta |
|:--|--:|--:|:--|
| C1 | 67.66 ± 4.35 | 64.74 ± 8.16 | +4.5 % (z 0.71) |
| C2 | 87.87 ± 7.06 | 76.83 ± 6.19 | +14.4 % (z 2.63) |
| C5 | 105.17 ± 17.71 | 102.12 ± 12.43 | +3.0 % (z 0.32) |
| C10 | 98.12 ± 9.88 | 85.01 ± 24.6 | +15.4 % (z 1.11) |

  Prefill C1 is −2.4 % (z −2.08). No decode cell is slower on arm 5. The profile's own noise floor
  is 7–25 % inter-boot, so the honest reading is **no regression, C2 a lead** — not a speed claim.
- **TTR and floors**: arm 5 **194.6 s** to port and **198.5 s** to HTTP; control 249.0 / 253.9 s.
  `MemAvailable` minima for arm 5 **12.01 / 12.68 / 12.38 / 12.00 GiB** on `.31/.32/.33/.35`,
  control 13.50 / 12.22 / 12.18 / 13.64 GiB. The 6.0 GiB guard was never approached.
- **Reachability (before delta 9)**: C10 runs under the 10-request cap (10 × 6 = 60 rows, inside
  the 64-row decode envelope). C16 and above could not: 16 × 6 = 96 rows is exactly the shape that
  killed boot 5 (`SM120 sparse-MLA has no decode kernel shape: num_tokens=96 … (num_tokens <= 64)`).
  That is verify-route work, not a cap raise — register row `ds4-arm5-verify-route-batch-cap`.
- **Verify route (eighth delta, `:fi073e`)**: the same rule as delta 8 governs the target-verify
  call. Above 64 rows 0.7.3 routes the call to its prefill variant, which admits only row-packed
  metadata tables, and `_forward_trtllm_decode` passed the combined table's column slices. Delta 9
  packs those two slices `.contiguous()` only when `bs > 64`, so the served ≤64-row decode keeps the
  sliced tables it was measured on. In-image and GPU-only (no serve), with the engine's own argument
  shape — 96 rows, 16 per-request `seq_lens`, no `cum_seq_lens_q` — the packed tables are **admitted
  and executed** (resolved plan variant 1, the prefill route) and the sliced control is refused with
  the boot-5 message; 128 packed rows are admitted too. SM12x visibility is the per-token sparse
  table alone: the SM120 dispatch (`mla/_core.py:2413-2434`) forwards neither `seq_lens` nor
  `cum_seq_lens_q`, and probe outputs are bitwise identical with and without both. Artifact
  `probe_verify_route.fi073e.json`; the decision is stated in `patch_dsv41_fi073.py` delta 9.
  **Measured 2026-11-11** (`:fi073e`, lease `session:tp4-20261111:arm5-verify:manual:1794414688`,
  task `eebf614384a7cc78_2e954f287339`, ready 273 s, recipe's own env —
  `MEM_FRACTION_STATIC=0.78`, `MAX_RUNNING_REQUESTS=16`, `CUDA_GRAPH_MAX_BS_DECODE=10`, no `-o`):
  canary greedy **`4183`** (19 prompt / 3 completion tokens, 2.858 s); **16 concurrent copies of
  the canary: 16/16 `4183`, 0 errors**, 2.091 s and a clean rerun 1.145 s. Those batches run
  target-verify at 96 rows (16 × 6), i.e. the routed prefill variant; the scheduler admitted
  1 + 15 new sequences in one step and decoded above the 10-request graph cap (`cuda graph:
  False`). **C16 line** (depth 0, pp 2048, tg 128, one run per invocation): the first line from
  this serve — **tg 68.89 t/s aggregate, pp 1691.7 t/s, TTFR 16.98 s, 82 s wall** — was taken while
  the 35 GB `:fi073e` carry ran from `.35` to `.34` (16:42:22Z–16:47:13Z) and `.35` was one of its
  ranks, so it is **contaminated and not quoted**; the 16/16 canary falsifier is a text-identity
  test and stands, and the fi073d ladder (measured before the carry) is unaffected. Clean fleet,
  five runs on one boot (same recipe env, `MEM_FRACTION_STATIC=0.78`, `MAX_RUNNING_REQUESTS=16`):
  **tg 85.67 ± 12.83 t/s, pp 2030.16 ± 455.10 t/s, TTFR 14.46 ± 3.95 s, 67.4 ± 8.6 s wall**, all
  rc=0, 0 serve-log errors per run (per-run tg 94.14 / 77.78 / 81.99 / 71.31 / 103.13 t/s). One
  boot's line, not a ladder cell: no cross-image claim and **not comparable to the fi073d
  `0.75` ladder** (different shaping). Host floor min `MemAvailable` **10.83 / 10.46 /
  11.36 / 10.05 GiB** on `.31/.32/.33/.35`; the 6.0 GiB guard never fired, the
  serve log showed no `ValueError`/`Traceback` after the concurrent runs, and the C16 benchmark
  returned rc=0. One run is a line, not a ladder cell: no cross-image
  throughput claim. Stopped by literal task id; 0 containers/0 volumes per rank; lease released
  by id (0 live leases).

Receipts: `head:~/benchmarks/arm5-fi073c-20261111/` — `RECEIPT-canary-fi073d.md` §§10–11,
`boot5b-fi073d/`, `boot6-arm3-canary/`, `boot7-arm5-ladder/`, `boot8-arm3-ladder/`;
verify-route build/probe and the blocked-serve record in
`head:~/benchmarks/arm5-verify-route-20261111/`; the clean-fleet five-run C16 line in
`head:~/benchmarks/arm5-c16-20261111/README.md`.

## zz-deepseek-v4.1-flash-1017-picom-tp4-1m (booted 2026-11-17)

Retired to `attic/ds4/` on 2026-11-18; the exact picom arm above superseded it, and the contract
it booted is still what the shipped arm ships.

| | |
|:--|:--|
| Recipe | `attic/ds4/zz-deepseek-v4.1-flash-1017-picom-tp4-1m.yaml` |
| Engine | [Picom-code/pico-dgx-ds4](https://github.com/Picom-code/pico-dgx-ds4) @ `22a39ac236d497d0…` (2026-11-20, release `v2.0`), MIT — a from-scratch C++/CUDA TP=4 engine (`dsgb10_rank`) with its own Rust front-end (`dsfront`), its own RDMA ring and its own chat encoding. Not SGLang, not vLLM, no NCCL, no PyTorch |
| Model | `deepseek-ai/DeepSeek-V4.1-Flash-1017`, pin `08c8657f…` — the lane's pin. Upstream validated at `1bae0e10`, whose 48 shards are byte-identical to this one (the only delta is `chat_template.jinja`, which this engine never reads: `dsfront` tokenises and chats from its own `--encoding 1017`) |
| Image | `ghcr.io/littlecedar/littlecedar-picom@sha256:eebd3c49…` (tag `ds41f-22a39ac`) — built from source 2026-12-09 at Picom v2.0 (`22a39ac2`, tagged release `7c6e68e6`), linux/arm64, 8.51 GB, from the three-patch series (PR #7 `--stream-tool-args`, PR #40 unit interval, PR #38 interleave-pct default 0) plus a build-time `cargo update -p tokio --precise 1.53.3` (RUSTSEC-2026-0386) ahead of the unchanged `--locked` build; GLP steering is Aneda's and is deliberately absent. `recipes/ds4/Dockerfile.picom-ds41f` pins the upstream commit, that series and both CUDA 13.5.0 base digests; the build gate is the binaries existing as AArch64, the merged front-end's own suite (54 tests across lib and bin, `cargo test --release --locked`), the image's static probes (`b700` ELF machine, `ldd` resolved, the tool-arg flag, steering strings **absent**, the build fingerprint) and the anonymous pull gate |
| Topology | TP=4: four engine processes, one per node, same argv except `--rank`; sparkrun runs one container per rank (`runtime: vllm` resolves to the vllm-distributed family, `tensor_parallel` at its default 1 — a distribution contract only: no torch world, no rendezvous gate) |
| Context / slots | 1,048,576 (`--max-ctx`), 16 slots of which 4 hold the full window, 32 GiB disk spill tier |
| Fabric | switched RoCE, `DSGB10_RING_DIRECT=2` (no relay); ring TCP bootstrap 18620; engine↔front-end over an AF_UNIX socket |
| Artifacts | per rank, built from the checkpoint on first boot under `/cache/runtime/picom/`: 72.38 GiB `.dsw` weight file (`dsw_convert`), 50.7 GB Engram shards (`engram_pack`), 518,048 B hash map; ~150 GB free per node and a one-time cost |
| Status | **Booted 2026-11-17, smoke-verified; one depth-0 ladder cell and the standard suite, no tuning ladder.** Two boots under the `session:picom-boot-20261117` lease: boot 1 (task `d1bde80396f656bb_158f604f1049`, image `5b09a688`, launcher with no pre-start RDMA gate) logged `RDMA device rocep1s0f0 not found` then `Aborted (core dumped) dsgb10_rank` and the launcher's `FATAL: the engine died before its socket appeared`, and its four containers were killed by the watchdog at 08:24:29Z (exit 137); boot 2 (task `58cddf1c62ba6578_c7d4546af373`) on this recipe's pin `1e529c67` reused boot 1's per-rank artifacts under `/cache/runtime/picom/`, had four ranks engine-ready in 13–17 s, `/v1/models` naming the checkpoint at `max_model_len` 1048576, one chat reply in 0.20 s, a streamed tool call whose first delta carried `function.name` (PR #7) before its arguments, and one image answered `Red` in 11.01 s (PR #15 + the supervised encoder), then was killed at 08:47:44Z (exit 137) by the launching session. Receipt `head:~/benchmarks/picom-20261117/` (per-session, not tracked). Upstream's 2026-11-11 numbers are theirs, on their bench, not ours: 84.6 chat / 144.0 code c1 tok/s, 376 tok/s at 16 distinct users, ~10k tok/s prefill, 1M context, images |
| License | MIT (upstream `LICENSE`/`NOTICE` unchanged) |

### What the engine brings

- 1M context via a 17-bit block index in the sparse-attention indexer; 16 slots, 4 of them big,
  smallest-fit admission — a different shape from the knapcio line's 16 uniform slots.
- Draft-side levers the lane has no equivalent of: a budget shared across sessions
  (`DSGB10_BUDGET=1`), one-pass drafting (`DSGB10_DRAFT1=6`), a wide step of 17-64 rows
  (`DSGB10_WIDE=64` + the cost gate `DSGB10_WIDE_COST=24,2.2,57,1.1`), a 4-bit draft head
  and FP8 Markov head (`--draft-head4 --draft-markov8`, one-user drafts only), a learned
  verify gate (`DSGB10_CF_MLP`, the shipped `tools/stack4/cfmlp_cml.bin`) and a certified
  LM head (`DSGB10_CERT=1`). Every one is upstream's production line, not a lane experiment.
- `DSGB10_RING_DIRECT=2` is stack5: on a switch each rank writes to all peers itself.
  Upstream measured +1.3-1.8 % single-user with the same bits. This arm is the only place
  in the lane where that mode is exercised.
- Vision runs through the checkpoint's own ViT as a side encoder, not a separate multimodal
  server. v2.0's tree carries that path (the encoder ships in `tools/vision`); this arm's launcher
  starts it as a supervised child: it is on by default, costs ~1 GiB of rank 0's GPU, and is one
  knob off (`-o env.PICOM_VISION=0`).
- `DSGB10_OEA` — their lossy batch-aware MoE re-route — ships **off** here. The arm defaults
  to strictly lossless; `-o env.PICOM_OEA=4,12,9` opts into upstream's production setting.

### Measured: depth-0 ladder and standard suite (2026-11-17)

The cells below are the shipped probe's; the production pair's confirmed cells are in
§Production arms, lower in this section.

One boot, `benchmarking/ds4-sglang-depth0-ladder.yaml` (depth 0, pp 2048, tg 128, 3 runs,
`PICOM_VISION=0` for the comparable cell), all runs cold — no prefix reuse on any 2048-token
request. Receipt `head:~/benchmarks/picom-ladder-20261117/`.

| cell | aggregate tok/s | per-stream tok/s | peak |
|:--|--:|--:|--:|
| C1 | 87.4 (74.8–99.4 spread) | 87.4 | 88 |
| C4 | 108.6 | 33.6 | 136 |
| C8 | 120.4 | 22.0 | 180 |
| C16 | 141.0 | 13.4 | 219 |

Prefill: 49.4k tok/s at c1 (41.6 ms estimated); the c4+ prefill aggregate reads 5.3k because
it is wave-serialized, not queueing. Standard suite: **93/100**, **28/30**, no transport errors,
per category 5/6, 6/6, 6/6, 6/6, 5/6, with partials TC-03 and TC-14 named.

The 49.4k prefill reading is the harness's `pp_throughput`, and it is not a prefill rate:
llama-benchy divides prompt tokens by time to the first *chunk*, and dsfront answers with a
content-free role delta before it has prefilled anything (`benchmarking/README.md` rule 5). The
comparable quantity is prompt tokens ÷ time to first token — a TTFT-normalized prefill rate that
still includes queueing and scheduler time, not raw prefill: **~5,200–5,300 tok/s** at pp2048 c1
(time to first token 384–391 ms, `picom-tuning-20261118/E0/ladder.json`) against knapcio SGLang's
**~3,600–3,730** (549–571 ms, `fabric-c1-20261118/{K-marked,K-control-2}`), so **≈1.45×**; at ~1M
the same rate by client-side wall clock is picom **10,071 tok/s** (980,835 tokens in 97.4 s,
`picom-tuning-20261118/README.md` §4) against SGLang's **4,077** (five boots, ~999k tokens,
`~/benchmarks/tp4-window-20261024/`), **≈2.47×**. Prefill CUDA
graphs are not a lever on the knapcio image: `python3 -m sglang.launch_server --help` does list
`--cuda-graph-backend-prefill`, but the engine refuses it while `--enable-decoder-swa-bounded-replay`
is on, which `boot.py:452` appends unconditionally and the image has no negated form for, and the
engine caps prefill graphs at `max_seq_len 16384` so longer contexts run eager prefill either way
(`head:~/benchmarks/prefill-graph-20261119/rejection.txt`).

Peak is not measured: dsfront ignores `return_token_ids` (200, no token ids in the body), so
llama-benchy falls back to its "no complete token_ids … using stream usage token count" path —
totals and per-stream/aggregate throughput are exact usage counts, but token arrival times are
interpolated and `peak` and the timeseries derive from those.

Vision off is the comparable setting (the knapcio line runs no side encoder); the production
shape keeps `PICOM_VISION=1`. Upstream's 376 tok/s at 16 distinct users is a different instrument on
the same engine: the section below measures it with their harness, on both sides of their shortcut.

One boot was lost to the instrument, not the arm: boot `…f6e2d245df66` (`PICOM_VISION=0`) was
stopped by `tools/boot-watchdog.py` while healthy, because the serve-pid pattern did not name
`dsgb10_rank`/`dsfront` and the endpoint probe read the keyed 401 as down; both are fixed in
`3e4a090`, whose default pattern names this engine. The 4/4-ready boots are the arm's behaviour;
that reap was the monitor's.

Still unexercised: `ring_test`, `PICOM_VERIFY=1`, and the vision encoder's supervised life — its
restart ladder, survival across an engine restart, and behaviour under text-only load; the image
path itself is exercised on two boots, with its cost in `vision.log` (`loaded 266 tensors in 10.0 s;
cuda allocated 0.90 GiB`) and gate 4's receipt.

### Measured: the 376 gap, two instruments and one knob (2026-11-17)

Two instruments, and only one can be set beside upstream's published figure. The ladder above is
llama-benchy on a prose corpus: 2048-token prompts, 128-token outputs, sampled at the server's default
temperature — the shape this lane quotes against the knapcio line. Upstream's own `tools/bench/bench.py`
(the pin's copy, sha256 `4aff8517…b97967`, unpatched) is the comparable one: 16 distinct code prompts,
512 output tokens, greedy, thinking off, a random prefix per request so no cache helps, completion
tokens ÷ wall. Their 376 is that second quantity.

| `bench.py` cell | boot A, lossless | boot B, `PICOM_OEA=4,12,9` | upstream |
|:--|--:|--:|--:|
| `distinct 16`, three runs | 321.4 / 325.9 / 327.6 — median **325.9** | 372.6 / 380.1 / 377.5 — median **377.5** | 376 |
| `copies 16` — prompt-content locality; the random prefix still defeats the cache, so it is not a caching cell and not the published number | 360.4 | 429.0 | 441 |
| `c1 9`, chat / code medians | 84.5 / 142.5 | 83.4 / 144.3 | 84.6 / 144.0 |

Same image both boots, vision off, tasks `58cddf1c62ba6578_23ca9ac7647c` and `…628c29fd7fb4`, receipts
`head:~/benchmarks/picom-gap-20261117/{boot-a,boot-b}/`. Within-boot spreads are 6.2 and 7.5 tok/s
against the +15.8 % median delta, but it is one boot per configuration, not an interleaved A/B. The
switch is evidenced in B and absent in A by the engine's own line — `moe: DSGB10_OEA re-routing on:
keep top 4, prefer the batch's core among top 12, from 9 rows` (B `rank.0.log:1965`, grep count 0 in A)
— and by `--setenv DSGB10_OEA=4,12,9` in B's rank-0 argv.

llama-benchy re-run at the comparable shape (depth 0, c16, tg 512, `-b extra_body=temperature=0`) reads
**tg 159.6 tok/s** (`boot-a/cell5-benchy.txt`). The ladder's 141.0 at c16 is not contradicted by it: same
instrument, 128-token sampled window instead of 512-token greedy. Nor does 159.6 sit beside their 325.9,
and not because the two instruments window differently — both divide a wall clock that includes prefill,
`bench.py` starting its timer before it spawns its threads and llama-benchy's aggregate doing the same —
but because of how much prefill is in that window: sixteen 2048-token prompts here against roughly twenty
tokens each there. The ladder's c16 run prices it at 6.1 s of a 14 s per-run window (41.9 s for three runs;
engine's own `e2e_ttft` steps, 0.38 → 6.14 s), ~44 %, where upstream's prefill is a rounding error.

**Verdict, LIKELY:** their 16-user figure was taken with `DSGB10_OEA=4,12,9` on. Our c1 medians match
theirs within ~1 % (worst 1.4 %) with it off, so the engine is not the slower one; turning it on
reproduces 376 to +0.4 %, and the lossless arm is 325.9 on their own instrument. The gap was two
instruments and one knob, not a defect.

Quality is why it ships off: upstream documents the re-route as lossy. One 48-token greedy prompt
returned byte-identical text in both boots (`picom arm online.`, usage 15+6=21), and that is not
quality parity — gate 7 in Open boot gates is the gate that decides it: house/needle and a ladder cell
with the switch on.

Not measured: depth > 0, concurrency other than 1 and 16, a second boot per configuration, vision (off
in both), tool calls. Boot A re-converted weights and Engram (its cache marker read `''`) and reported
TTR 166.4 s against B's cached 27.7 s, so that readiness delta belongs to the cache, not to OEA.

### Measured: one instrument, both engines (2026-11-17)

The engine-by-engine comparison — axis table, mechanisms, and what is not comparable — is
[`PICOM-VS-KNAPCIO.md`](PICOM-VS-KNAPCIO.md); this section stays the lane's own measurement record. The
agentic coding comparison — multi-step read/patch/verify tasks graded offline — is [`AGENTIC-BATTERY.md`](AGENTIC-BATTERY.md).

The same script on both arms — upstream's `tools/bench/bench.py`, sha256 `4aff8517…b97967`, byte-identical
in both receipts — `distinct 16`, 512 output tokens, greedy, thinking off, a random prefix per request so the
cache cannot help, completion tokens ÷ wall. Same four ranks, same day, one boot per configuration, run back
to back in the order **picom lossless, picom OEA, knapcio** — not an interleaved A/B, so only each boot's own
spread bounds its number.

| cell | knapcio SGLang (shipped arm) | picom, lossless | picom, `PICOM_OEA=4,12,9` |
|:--|--:|--:|--:|
| `distinct 16`, runs | 354.1 / 352.9 / 368.6 — median **354.1** | 321.4 / 325.9 / 327.6 — median **325.9** | 372.6 / 380.1 / 377.5 — median **377.5** |
| `copies 16` (content locality; the random prefix still defeats the cache, so not a caching cell) | 334.8 | 360.4 | 429.0 |
| `c1 9` medians, chat / code | 64.8 / 119.8 | 84.5 / 142.5 | 83.4 / 144.3 |
| fixed greedy prompt (`max_tokens: 48`, temperature 0) | `picom arm online.` — 16+6 = 22 tokens | same text — 15+6 = 21 | same text — 15+6 = 21 |
| time to ready (HTTP-ready, container start) | **708.4 s** | 166.4 s cold marker, else **27.7 s** | 27.7 s |

Receipts `head:~/benchmarks/knapcio-bench-20261117/` (task `b020d2dd178343a5_8f5130842aa0`, image
`7c3cb394…`, keyless endpoint) and `head:~/benchmarks/picom-gap-20261117/{boot-a,boot-b}/` (picom tasks
`58cddf1c62ba6578_23ca9ac7647c` / `…628c29fd7fb4`).

- **16 users: the shipped SGLang arm is 8.7 % ahead of the lossless picom arm** (354.1 vs 325.9) and 6.6 %
  behind the OEA run (377.5). The picom boot's spread is the tighter of the two, 6.2 against 15.7 tok/s.
- **1 user: picom is ahead — +30.4 % chat, +19.0 % code** (84.5 against 64.8; 142.5 against 119.8). That is
  the arm's character, not a verdict: faster single-stream decode, weaker at concurrency — and the SGLang
  line's concurrency comes from exactly the batching and chunked-prefill tuning this lane measures
  (`chunked_prefill_size=16384`, `max_running_requests=16`), which is where to look before calling either
  engine better.
- **Not a leaderboard row.** The arms are not the same shape — knapcio carries a 1M-context KV budget under
  `MEM_FRACTION_STATIC` 0.78 with SGLang's own batching and DSpark k=5, picom runs its own scheduler and 16
  slots of which 4 hold the full window — and it is one boot per configuration in a fixed order.
- **The fixed prompt is a smoke check.** Both engines returned `picom arm online.` at temperature 0 (6
  completion tokens each; the prompt counts differ by one, 16 against 15, because each engine tokenises with
  its own encoding). One line is not a quality measurement.
- **Time to ready is a window-sizing fact, not a performance verdict:** 708.4 s against 27.7 s, where 27.7 s
  is this picom arm on its warm artifact cache and 166.4 s is the same arm cold — not a universal figure.

### Behavioural traps (client-facing)

- **Sampling is the default.** A request naming neither gets `temperature` 1.0 and `top_p` 0.95, and
  `top_p: 0` is rewritten to temperature 0 with top_p 1; `presence_penalty` and `frequency_penalty`
  are never read at all (`frontend/src/main.rs:24`, `frontend/src/server.rs:531-538`).
- **Unread fields are dropped, not refused.** The parser looks up a fixed key list, so
  `return_token_ids` does nothing and the response is still 200 — our exact llama-benchy measurement
  payload came back `has_token_ids=False` (`frontend/src/server.rs:548`,
  `picom-ladder-20261117/preflight-transcript.txt:18,23`).
- **Sessions are matched by text, not named.** The longest shared prompt prefix picks the session and
  a match needs 64 shared bytes; below that the log reads `shares N bytes (under 64)` and the request
  starts cold (`frontend/src/session.rs:3-21,61`).
- **The session table is disk state, and in our receipts it was never written.** `run/front.table` is
  saved at stop and taken back next start, both reported in the launch log; every boot we hold printed
  `session table: none saved at /cache/runtime/picom/run/front.table`
  (`frontend/src/server.rs:87-101`, `docs/engine.md:1186`, `picom-ladder-20261117/launch.log:64`).
- **Admission is 16 slots, 4 of them big, and overflow waits instead of failing.** The picker fills
  small slots first and never takes a slot too small for the request; queued requests rotate in
  64-token turns (observed `2 slices, paused 0.77 s`)
  (`recipes/ds4/mods/picom-launcher/launch.sh:190`, `engine/server/serve.cpp:1200-1206`,
  `engine/server/main.cpp:301`, `picom-gap-20261117/boot-a/rank.0.log:557`).
- **Vision is a separate supervised child.** Rank 0 runs the encoder and the front-end reaches it by
  `--vision-addr`; with `PICOM_VISION=0` an image request is a 400, measured as
  `"image, audio and video input are not supported"`. Its 2/10/60/300/900 s restart ladder has never
  fired — no receipt carries a `vision encoder exited` line
  (`recipes/ds4/mods/picom-launcher/launch.sh:257,271`, `picom-watchdog-20261117/smoke-transcript.txt:19-20`).
- **Drafting verifies 5 tokens per step, and poor acceptance only costs speed.** `kDraft` is 5 and the
  rank log prints verified and accepted per step (`5.00 drafts verified and 4.00 accepted per step`);
  no error path exists for low acceptance (`engine/dspark/dspark.h:27`,
  `picom-20261117/rank-logs-boot2.txt:17`).
- **Tool-call arguments stream as deltas with the name first.** Our PR #7 patch turns that on; the
  smoke stream carries `function.name` with empty `arguments` in its first chunk, then argument
  fragments (`recipes/ds4/picom-pr7-stream-tool-args.patch`,
  `picom-verify-20261117/smoke-transcript.txt:9-17`).
- **No reasoning tokens.** Usage always reports `completion_tokens_details.reasoning_tokens: 0`
  (`picom-verify-20261117/smoke-transcript.txt:5`).

Checked and dropped: presence/frequency-penalty defaults (the front-end has no such fields),
`chat_template_kwargs` as an ignored field (it is read for the thinking switch), `DSGB10_DRAFT1=6` as
the verify count (it selects wide drafting; the count is `kDraft`), and observed `under 64` and
saved-table log lines (neither appears in our receipts, so both are cited from code).

### Upstream changes integrated

v2.0 is the pin, so the series carries only what is not in the release: two tracked patches,
COPYed into the build and applied in this order — `recipes/ds4/picom-pr7-stream-tool-args.patch`
(upstream's 2026-11-28 diff, applied verbatim) and `picom-pr40-unit-interval.patch`. GLP steering
is deliberately absent: it is the Aneda arm's capability and this image serves one stock name. The
merged frontend's own tests are the acceptance (run in the build stage, not assumed), and the build
stage recomputes the series fingerprint the upgrade script passes, so a changed series cannot ship
under the pinned label.

**The former steered name on this arm.** Picom serves one model and upstream v2.0's `dsfront` never
reads a request's `model` field: `/v1/models` lists only the stock name, and a request that still
sends `deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless` is answered by the stock model **silently,
with HTTP 200**, not refused. The steered name is meaningful only on the Aneda arm, which carries
the selector and the GLP vector; a client moving from the old Picom steering arm must change its
model string and its expectations, not only its endpoint.

- **PR #7 @ `f9fce145` — `--stream-tool-args`.** A stream carries each tool call's name when it
  parses and its arguments as they arrive, in OpenAI's streaming shape. Upstream ships it opt-in;
  this arm turns it on (`PICOM_STREAM_TOOL_ARGS=1`) for agent clients. A call that is cut off
  leaves its client unfinished arguments — the reason it is opt-in upstream, and the residual
  risk accepted here.
- **PR #40 @ `8eac8b1` — the unit interval.** float32 `unit() == 1.0` produced +inf Gumbel noise;
  the patch clamps and switches to log1p.

v2.0 ships the vision encoder and its video frame reader in `tools/vision`; the image carries both
scripts and the launcher starts the encoder itself, so no service runner is applied.

Both knobs stay one-knob rollbacks without a rebuild: `-o env.PICOM_VISION=0` (images then answer
400, text unaffected) and `-o env.PICOM_STREAM_TOOL_ARGS=0`.

### Run it

```bash
# `-H` is enough: each rank derives its own rail tail from its RoCE GID and the ranks
# exchange the rest at serve time (rank 0's address comes from sparkrun's hook env).
sparkrun run recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml \
  -H <ip0>,<ip1>,<ip2>,<ip3>
# Pin the list instead when a node's GID is not the fleet's usual tail:
#   -o env.PICOM_RANK_TAILS=31,32,33,34   (checked against each node's own rail GID)
```

- First boot writes this rank's weight file and Engram shards (one-time, `port_timeout_s`
  10800 covers it); later boots start in minutes. `PICOM_VERIFY=1` adds a full byte compare.
- `/health` is keyless and is what sparkrun probes; `/v1/*` is keyless too: `PICOM_AUTH` is
  `0` by default because the network's fronting proxy owns authentication. `PICOM_AUTH=1`
  regenerates the key at `/cache/runtime/picom/run/api-key` on rank 0 and requires it.
- Measurement commands (`sparkrun benchmark performance` and `benchmark run`) against a
  `PICOM_AUTH=1` serve need `--api-key-env PICOM_API_KEY`, so the key's content must be in the **head's** environment while the
  file itself is on **rank 0** — the head has no such leaf. For this recipe's pin `08c8657f…` it is
  `~/.cache/sparkrun/runtime-cache/vllm/deepseek-ai__DeepSeek-V4.1-Flash-1017-b03807ac/picom/run/api-key`
  (48 hex chars, mode 600); sparkrun names that leaf after the model and revision, so a re-pin moves
  the hash, and `ls -d ~/.cache/sparkrun/runtime-cache/vllm/*Flash-1017*/picom/run/api-key` on rank 0
  names it (only the picom leaf carries a `picom/` directory). Never pass the key via `-b`/`-o` —
  `-b api_key=…` is rejected, and both leak it into argv and logs.
- Images work by default (`PICOM_VISION=1`): rank 0 runs the checkpoint's ViT as a supervised
  side encoder and `dsfront` gets `--vision-addr`; the encoder's log is `logs/vision.log`.
  Tool-call streams carry arguments as they arrive (`PICOM_STREAM_TOOL_ARGS=1`).
- Logs: `/cache/runtime/picom/logs/rank.<r>.log` and, on rank 0, `front.log` and `vision.log`.
  No `/metrics` on this engine, so cells are taken from the client side (`benchmarking/`),
  never scraped.

### Fabric contract (why NEXT_DEV* == PREV_DEV*)

Upstream's reference fleet is a cabled ring: port f0 faces rank r+1, f1 faces r-1, two RDMA
devices per port. This fleet's f1 ports are **down** (probed on `.30` and `.31`, 2026-11-17:
`rocep1s0f1`/`roceP2p1s0f1` `PORT_DOWN`), and both f0 devices are up on `192.168.0.x` /
`192.168.1.x`. So the ring's two directions ride the same two devices; the engine accepts one
QP per role, and its GID check passes because each address named for a role is on the device
named for it. `recipes/ds4/mods/picom-launcher/run.sh` resolves the devices, both /24s and the
GID index per node — sparkrun injects `NCCL_IB_HCA`/`NCCL_IB_GID_INDEX`, and each device's
IPv4 comes from its own RoCE v2 GID in sysfs — then `fleet-render.sh` emits that shape and
fails closed on a wrong tail count or a device whose GID does not carry the declared /24.

Hard preconditions, each a start gate the 2026-11-17 smoke depended on (the receipt records the engine
starting under them, not a per-condition probe): one IPv4 per netdev;
the same RoCEv2 IPv4 GID index on both f0 devices (3 on this fleet, now derived per boot
rather than declared); all four `PREV_IP0`s in one
L2 domain; `kho=off` (already fleet-wide); ≥100 GiB `MemAvailable` after the page-cache drop.
The 2026-11-18 fabric probe
(`head:~/benchmarks/picom-prod-20261118/paired-20261118/fabric-probe/`) confirmed jumbo frames end
to end (host MTU 9000, switch `mtu=9000 l2mtu=9500`), and the switch-side re-check
(`head:~/benchmarks/picom-prod-20261118/fabric-probe-recheck/`) shows the switch statically
enabling PFC for traffic class 3 only, hardware-offloaded, on all six host ports, while the hosts
have PFC off on every priority under OS-controlled DCBX (the switch has no DCBX) and all traffic
classifies to tc1 because host RoCE ToS/DSCP is 0 and every port uses `profile=default`. So
end-to-end priority flow control is not in effect, and no priority pause frame, CNP or queue-3
packet has moved, which keeps the flow-control clause withdrawn — now for the right reason — and the
picom QP `hop_limit` still has no readable surface.

### Open boot gates

1. `ring_test` over the switched fabric — **still open**: upstream has no switch deployment, and the
   receipt carries no `ring_test` run; the engine starting is not a link test.
2. `dsw_convert --plan` on `08c8657f` — **crossed**: `prepare_weights` in
   `recipes/ds4/mods/picom-launcher/launch.sh` runs
   `dsw_convert --ckpt "${MODEL}" --rank "${R}" --plan` under `|| die` immediately before every
   conversion, so no rank can write a weight file with the plan failing, and the four
   `weights/rankN.dsw` files on the four rank hosts (03:17 ET conversion boot) plus each rank's
   `picom/logs/rank.N.log` `converting …snapshots/08c8657f…` → `weight file ready` lines with no
   `FATAL` are that boot's product. A boot that reuses those files does not re-run the plan: it runs
   only in the conversion branch.
3. The CF MLP gate accepted by all four ranks and the engine's AF_UNIX socket appearing — **crossed**:
   each rank's engine log (`/cache/runtime/picom/logs/rank.N.log` in that rank's runtime-cache leaf;
   the copied extract is `rank-{0,1,2,3}-boot3.log` under `head:~/benchmarks/picom-verify-20261117/`)
   carries the engine's own startup line `spec: rank N: confidence MLP /opt/picom/cfmlp_cml.bin
   (hash 44161c51, dbg 0) for one-session drafts` for N = 0,1,2,3, and rank 0 logs
   `serve: listening on /cache/runtime/picom/run/engine.sock`; the engine naming the file, hash and
   mode it loaded at startup is the gate's evidence — no separate "CF-MLP acceptance test" exists.
4. `/v1/models` naming `deepseek-ai/DeepSeek-V4.1-Flash-1017`, one chat reply, and one image
   request through the supervised encoder (its ~1 GiB on rank 0 is the first real fit check) —
   **crossed**: `/v1/models`, the chat reply, the streamed tool call and the image all answered
   HTTP 200 on the boot 2 receipt (0.20 s chat, 11.01 s image).
5. **Cleared 2026-11-17 — the image was `internal` after the push**: the GHCR package
   `littlecedar-picom` held the pinned digest but minted no anonymous pull token (`ghcr.io/token`
   answered 401), so the "published artifacts must be public" rule was unsatisfied. Closed the
   same day by the two-call probe AGENTS.md §"Published artifacts must be public" prescribes:
   the anonymous token answers 200, and `DOCKER_CONFIG=$(mktemp -d) docker manifest inspect` of
   the pinned digest resolves it with no credentials — re-probe that against whatever digest the
   recipe pins when you read this, since the manifest and config identity change with every
   rebuild. Anonymous pull is the acceptance, not the tag's existence; `tools/refresh-sweep.py`
   re-checks it nightly.
6. **Partly cleared 2026-11-17 — the first image shipped `libibverbs` without `ibverbs-providers`**:
   boot 1 (image `5b09a688`, launcher without a pre-start gate) logged
   `libibverbs: Warning: couldn't open config directory '/etc/libibverbs.d'.`, then
   `RDMA device rocep1s0f0 not found`, then `Aborted (core dumped) dsgb10_rank`, then the
   launcher's `FATAL: the engine died before its socket appeared`. The runtime stage now installs
   `ibverbs-providers`, `librdmacm1t64` and `ibverbs-utils`; the build gates `ibv_devinfo -l` on the
   provider-config warning and asserts `/etc/libibverbs.d/mlx5.driver` plus `libmlx5-rdmav*.so`; the
   launcher has a fail-closed pre-start gate naming any missing
   `${PICOM_DEV_A}`/`${PICOM_DEV_B}` (now read from the rendered fleet file). Boot 2 (`1e529c67`) prints `[picom-launcher] rank N: RDMA
   devices visible: rocep1s0f0 roceP2p1s0f0` before starting the engine. Re-probe on every rebuild —
   a new digest is a new image, not this receipt.
7. **Cleared 2026-11-18 — house, needle and one ladder cell against the knapcio line**:
   house **37/37** and needle **3/3 at 131,072** on both picom arms (`final-20261118/bootA-exact/`,
   `bootB-oea/`), and the E2/K2 ladder cells in one window (`paired-20261118/E2/`, `K2/`) —
   the only comparison this lane can quote, and the reason the arm exists.
8. **Open hazard — pid-1 survival**: boot 1's rank-0 launcher printed `FATAL` yet its container was
   killed by the watchdog at 08:24:29Z (exit 137) instead of exiting itself; pid-1 survival through
   its helper children is unresolved.

### Production arms (2026-11-18)

The shipped arm. Its lossy `-oea` twin was retired to `attic/ds4/` on 2026-12-22
(batch `retire-ab26df936e1d`). It is this image digest (`1e529c67…`), 1M context, 16 slots
(4 big), `PICOM_MAX_TOKENS=262144`, and the shipped engine argv plus
`--prefill-rows 16384 --snap-every 2048`; the endpoint is keyless (`PICOM_AUTH=0`), as is
`/health`. Receipt
root `head:~/benchmarks/picom-prod-20261118/`; each boot's lane cells are its own
`phase5/` or `phase6/` directory of that root.

Watch the arm with `tools/boot-watchdog.py --require-inference`: keyless `/health` answers
about 90 s before the engine exists, so a run without the flag reads healthy at t=1 s and exits 0
on a boot that cannot answer (`head:~/benchmarks/picom-bareh-20261120-head/watchdog.log`). These
endpoints are keyless, so the probe runs keyless too; an arm that sets `PICOM_AUTH` needs its
bearer readable where the watchdog runs — a host copy of `--api-key-file`, or `--node` so the
probe reads `/cache/runtime/picom/run/api-key` through `docker exec` on the rank container — and
when neither reads it, every check is `no_probe`, never healthy. `run-arm.sh` passes the flag for
these arms; a manual launch must pass it.

- `deepseek-v4.1-flash-1017-picom-tp4-1m.yaml` — the exact arm, strictly lossless
  (`PICOM_OEA` empty). Confirmed 2026-11-18 on its own boot, 5-run concurrency ladder
  (d0, pp 2048, tg 128): **C1 83.4, C2 90.8, C5 111.5, C10 129.2** tok/s
  (`phase5/ladder.csv`); on the single post-fix battery, three unpolluted runs,
  agentic **13/13, 13/13, 12/13** at **125.1 / 133.4 / 110.2 s** total, run 3 missing
  `golden-regression` (`final-20261118/bootA-exact/`), which leads the production
  SGLang line's **147.1 / 152.9 / 152.9 s** on that same battery
  (`head:~/benchmarks/picom-prod-20261118/knapcio-newfix-20261118/`) by **18.2 %** at
  the median, ranges disjoint in the sample — LIKELY, one boot per arm against the
  ~7 % inter-boot floor — and the socket task now runs 11.4 / 11.1 / 8.7 s; house **37/37**,
  needle **3/3** at 131,072 in 12.1 s and the
  983,040-token prefill **PASS** in 97.1 s (980,868 prompt tokens).
- `attic/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml` (retired 2026-12-22, batch `retire-ab26df936e1d`) — identical plus
  `PICOM_OEA=4,12,9`, the lossy batch-aware MoE re-route. Same ladder on its own
  boot: **C1 87.1, C2 90.9, C5 117.6, C10 134.4** tok/s (`phase6/ladder.csv`), i.e.
  **+5.4 % at C5 and +4.0 % at C10** and C1 +4.5 % against the exact boot — one boot
  per side, not a repeated measurement. What it buys that with is a batch-dependent
  approximation, not a second engine: the same prompt answered alone is exact, the
  same prompt inside a ≥9-row step is not (mechanism in
  [The lossy arm's bar](#the-lossy-arms-bar) below). Accuracy on that same single battery, three
  unpolluted runs: agentic **13/13, 12/13, 12/13** at **108.1 / 136.7 / 131.8 s** total,
  runs 2–3 missing `shell-repro-rounding` (`final-20261118/bootB-oea/`), which sits
  inside the exact arm's own **110.2–133.4 s** range (medians 131.8 against 125.1,
  inside either arm's 21–24 % run-to-run spread), so the shortcut's only measured
  advantage is the concurrency ladder. Both arms lead the SGLang line's
  **147.1–152.9 s** on that battery, this one by **13.8 %** at the median with ranges
  disjoint in the sample — LIKELY, one boot per arm against the ~7 % inter-boot floor —
  and the socket task now runs 11.4 / 11.0 / 10.8 s — house **37/37**, needles 3/3 at
  131,072 and PASS at 983,040. No accuracy loss was found on the house or needle
  cells; that is not a guarantee beyond them. Roll back by serving the exact arm:
  same image digest, `PICOM_OEA: ""`, no rebuild.

**The arm launches from `-H` alone, and must not set `tensor_parallel`.** Two
declarations carry that and are guarded by `tests/test_ds4_recipes.py`
(`PicomLaneContract.test_bare_host_launch_declarations`, with a mutation control per
declaration in `PicomLaneNegativeControls`):

- `metadata.model_vram: 64.3` — the engine's **per-rank** share (257.0 GiB / 4). The
  estimator shards only by `tp*pp` (`models/vram.py:864`), so at `tp` 1 the picker
  otherwise reads 257.0 GiB against a 108.9 GiB budget and disables every row with
  "no headroom" (`cli/_monitor_recipes.py:756-758`). Caveat: the field is documented as
  the model's **total** VRAM (`models/vram.py:791`), so the recipe's reported model size
  reads 64.3 GiB, low, until that doc/code mismatch is fixed.
- `cluster_config.remote_cache_dir: /mnt/beegfs/huggingface` — the HF cache's realpath.
  sparkrun realpaths the prepared binding (`models/host_io.py:133-139`) but mounts the
  configured string (`orchestration/primitives.py:70-91`), so a bare `-H` launch (an
  anonymous cluster keeps model distribution on) refuses the symlinked cache with
  "prepared model is not visible through the workload mounts". A named profile that
  disables distribution never reaches that check, which is why `WOPR` boots hid it.

The four rail tails are no longer an input either: the launcher derives each node's own
tail from its RoCE GID and exchanges the other three over the management network, using
rank 0's address from sparkrun's pre_exec hook environment. `PICOM_RANK_TAILS` remains an
override. Mechanism, port choice and the fail-closed deadline are in
`mods/picom-launcher/README.md`.

**Do not set `defaults.tensor_parallel` on the arm — it is fatal here, not a
sizing hint.** sparkrun reads it as a torch-distributed contract:
`runtimes/vllm_distributed.py:54-62` and `:315-334` append
`--nnodes/--node-rank/--master-addr/--master-port [--headless]` to the launcher's
argv, and `:84-91` `native_rendezvous_port` then returns 25000, which
`runtimes/_cluster_ops.py:1102-1139` waits on for 60 × 2 s and then tears down with
`cleanup_after_failure(…, "head node did not become ready")`. This engine binds 8000
(dsfront) and 18620 (rail bootstrap), never 25000. The argv additions alone would be
tolerated (`mods/picom-launcher/launch.sh:31-33` drops unknown tokens); the gate is
what kills the boot. That is also why the recipe picker rejected the row before
`metadata.model_vram` existed.

The three `zz-ds4-1017-picom-*` arms below are the experiment record that selected
this configuration; the shipped exact arm supersedes them for serving.

**Thinking is an operator knob, off by default.** Per request:
`chat_template_kwargs: {thinking: true}` (with `reasoning_effort`); or default the
whole serve on with `PICOM_FRONT_ARGS=--thinking`, which the launcher word-splits and
appends to `dsfront`'s argv (`launch.sh:308,327`). Reasoning text is re-injected into
history, so it costs prompt bytes on later tool turns (`encoding.rs:906`). Measured
2026-11-19 on the exact arm: 19 reasoning tokens on a 3-token answer, content intact,
`head:~/benchmarks/picom-thinking-20261119/`.

#### The lossy arm's bar

`PICOM_OEA=4,12,9` is a decision, not a toggle. The arm was shipped — never the
default serve — while every gate below held with a receipt of its own; it was retired
to `attic/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml` on 2026-12-22 (batch
`retire-ab26df936e1d`) rather than shipped with a caveat.

**What the knob approximates away.** The exact router takes each row's top 6 of
`sqrt(softplus(logit)) + bias` (`engine/kernels/common.cuh:266-318`, pinned source
`7c123ad4`). With the knob set, every MoE call of at least 9 rows re-routes, uniformly
across the call (`engine/kernels/moe.cu:78`): each row's top 4 stay verbatim, and its
last two picks are taken from its ranks 5–12, preferring an expert already in the
*batch's core* — the union of every row's own top 4 (`moe.cu:83-87`,
`common.cuh:366-369`) — with leftovers filled in rank order (`common.cuh:370-372`). The
six chosen scores are then renormalised (`common.cuh:373-377`), so the weights move
with the set and not only the expert identities. Two consequences are structural, not
tunable: a row can cast another row's fifth-best expert where it would have used its
own second-best of the tail, so **the answer depends on what else is in the batch** (a
prompt answered alone is a 1-row call and stays exact; the same prompt inside a ≥9-row
step is not); and only calls routed from logits (`moe_routed`) can re-route — a call
handed precomputed `idx/wts` cannot (`moe.cu:1437-1449` against `:1451-1468`). Most
exposed are tasks whose answer rides on a rarely-selected expert: long-tail names and
identifiers, and continuations whose preferred expert the rest of the batch does not
share. This is **not** a measured per-token loss — no cell decomposes logit divergence,
and the batch-shape probe is what would.

Stayed shipped — never the default serve — while all of these held; gate 5 is met by the
2026-11-18/19 tuning window, gate 4 is met by the full BFCL leg below, and gates 1–3 stand as
written:

1. **Identity, offline and on the box.** The twin is the exact arm plus one env key
   (`tests/test_ds4_recipes.py`, `PicomOeaArmContract`, controls included), and the
   arm's rank-0 log carries `moe: DSGB10_OEA re-routing on: keep top 4, prefer the
   batch's core among top 12, from 9 rows` (`engine/kernels/moe.cu:1459`) exactly once,
   while the exact arm's log carries no such line.
2. **Throughput, two boots per arm.** C5 and C10 ahead of the exact arm on the same
   image in one window, boots interleaved, ≥5 ladder runs per cell, every boot
   `--fresh` (a run without it prints the archived table and writes nothing,
   `paired-20261118/L2/ladder.log`). The shipped +5.4 % C5 / +4.0 % C10 read one boot
   per side (`phase5/ladder.csv`, `phase6/ladder.csv`); that is a start, not this gate.
   **Measured 2026-11-19 and still open** — see
   [the final ladder window](#measured-final-ladder-window-2026-11-19) below.
3. **Accuracy parity on clean runs.** House 37/37, needle 3/3 at 131,072 and PASS at
   983,040, and the 13-task agentic totals inside the exact arm's range, on receipts
   whose `polluted_runs` and `harness_timeouts` are 0 (`final-20261118/bootA-exact/`,
   `bootB-oea/`).
4. **Tool-calling parity.** The scoped 100-question leg (87/100 both, `paired-20261118/E1/`,
   `K1/`) was the earlier reading and did not clear this. The full BFCL leg — 1,240 questions,
   fixture `61fc0608…`, `--max-tokens 4096`, temperature 0, `tool_choice auto` — ran and reads
   **E 1,094 / L 1,094 / K 1,092** with `transport_errors` 0
   (`head:~/benchmarks/fabric-lossless-20261118/{E1,L1,K1}/bfcl_*.json`), no worse than the
   exact arm: **met 2026-11-18**.
5. **Batch-shape probe.** A fixed prompt set with graded answers, temperature 0, each
   prompt once alone and once inside a 16-request burst, on both arms. Record the
   twin's alone-vs-batch agreement rate and name the classes that flip; a graded answer
   that flips is measured exposure, not noise. **Met 2026-11-18/19:** 16 graded prompts on
   both arms, **0/16** answers changed between alone and simultaneous, 16/16 correct in
   both shapes (`head:~/benchmarks/picom-tuning-20261118/README.md`).

**Demote** on any of: a lost house, needle or agentic task on an unpolluted run; the
full-leg BFCL below the exact arm; the ladder lead failing to reproduce on a second
boot per side; or the probe flipping a graded answer in tool-call arguments or a code
patch. **Roll back** by serving `deepseek-v4.1-flash-1017-picom-tp4-1m.yaml` — same
image digest and every other env key, `PICOM_OEA: ""` — so the only cost is the ladder
delta, and the twin is archived as the experiment record at `attic/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml`.

#### Measured: final ladder window (2026-11-19)

Six boots, order **E, K, L, L, K, E**, ranks `.31`–`.34`, lease and window lock held, one
instrument on every boot: `benchmarking/concurrency-ladder.yaml`, depth 0, pp 2048, tg 128,
5 runs/cell, `--skip-run --fresh`. Receipt `head:~/benchmarks/final-ladder-20261119/README.md`
(the rules were written before the first boot, `ADMISSION.md`). **This is the first window with a
ladder on every boot of the alternation**, not the earlier pattern where only each arm's second
boot carried one.

| boot | arm | TTR port / HTTP | C1 | C2 | C5 | C10 tok/s (CV) |
|:--|:--|:--|:--|:--|:--|:--|
| E1 | picom exact | 25.8 / 25.8 s | 87.08 | 96.65 | 116.41 | 126.07 (4.71 %) |
| K1 | knapcio | 702.3 / 755.7 s | 51.02† | 88.75 | 128.21 | 150.26 (7.20 %) |
| L1 | picom lossy | 26.3 / 26.3 s | 85.33 | 97.21‡ | 116.93 | 134.42 (3.15 %) |
| L2 | picom lossy | 26.6 / 26.6 s | 85.56 | 93.82 | 123.17 | 134.60 (3.92 %) |
| K2 | knapcio | 699.0 / 712.2 s | 65.72 | 90.98 | 127.28 | 155.79 (7.94 %) |
| E2 | picom exact | 26.2 / 26.2 s | 81.01 | 90.56 | 108.25 | 127.92 (2.71 %) |

Arm medians, exact / lossy / knapcio: C1 **84.05 / 85.45 / 65.72†**, C2 **93.61 / 93.82 / 89.87**,
C5 **112.33 / 120.05 / 127.75**, C10 **127.00 / 134.51 / 153.02**. † K1's C1 is inadmissible at
**36.87 % within-cell CV with no retry** — the CV-retry rule post-dates that boot — and ‡ L1's C2
is inadmissible at 10.17 %, its retry at 17.52 % also failing: both cells are quoted and never
ranked or averaged, which is why knapcio's C1 median rests on K2 alone.

**Gate 2 verdict: still open, no throughput claim.** Cell admission and cross-boot comparison used
one adjudication rule — a cell keeps its boot's first ladder unless that ladder breached 10 % CV,
in which case that boot's single `-retry` ladder decides. Both arms' C5 and C10 cells cleared
admission and the lossy medians are ahead at both, but a lead only counts if it exceeds the exact
pair's own boot-to-boot spread, and only C10 does:

| cell | exact (E1, E2) → median | exact own spread | lossy (L1, L2) → median | lossy lead | verdict |
|:--|:--|--:|:--|--:|:--|
| C5 | 116.41 / 108.25 → **112.33** | **7.27 %** (8.16 / 112.33) | 116.93 / 123.17 → **120.05** | **6.87 %** (7.72 / 112.33) | **fails** — 6.87 % < 7.27 % |
| C10 | 126.07 / 127.92 → **127.00** | **1.46 %** (1.85 / 127.00) | 134.42 / 134.60 → **134.51** | **5.92 %** (7.52 / 127.00) | **passes** — 5.92 % > 1.46 % |

Both cells had to clear, so the gate stays open and the arm keeps shipping **without** a
throughput claim; nothing is demoted, because a gate that has not been cleared has not failed. A
reader who rejects the rule above should note it cuts both ways: quoting E2's retry C5 (110.64)
instead of its first ladder (108.25) shrinks the exact spread to 5.2 % and would clear C5.

#### Measured: picom knob tuning window (2026-11-18/19)

Five boots, control first, one knob each, 5 runs/cell at depth 0, pp 2048, tg 128
(`--skip-run --fresh`), on the production digest `1e529c67…`. The control reads C1 **88.1**
(CV 3.6 %), C2 **96.6** (8.0 %), C5 **110.8** (2.0 %), C10 **125.1** (7.5 %) tok/s, agentic
13/13 on both passes, 0/16 batch-shape answers changed. Receipt
`head:~/benchmarks/picom-tuning-20261118/README.md`.

| knob | C1 / C2 / C5 / C10 tok/s | vs control | verdict |
|:--|:--|:--|:--|
| `--spec-cost 19.4,3.6,3.3` | 85.2 / 94.2 / 115.8 / 127.6 | −3.3 / −2.5 / +4.5 / +2.0 % | dropped |
| `--slice 128` | 92.0 / 92.8 / 110.5 / 130.6 | +4.4 / −3.9 / −0.3 / +4.4 % | dropped — no target cell clears 5 %, C2 loses 3.9 % |
| `--small-rows 16` | refused at argument parse | — | not a lever |
| `--ring-cap 16777216` | 983,040 needle prefill 98.4 s vs 97.4 s | +1.0 % worse | dropped |
| `PICOM_OEA=4,12,9` (lossy twin) | 83.2 / 96.8 / 118.5 / 139.7 | −5.6 / +0.2 / +6.9 / +11.7 % | shipped; second same-window confirmation |

Nothing earned a recipe line. Two of the four knobs are not levers at all:
`--spec-cost 19.4,3.6,3.3` is the engine's own default — `engine/server/main.cpp` (pin
`7c123ad4`) holds `float spec_cost[3] = {19.4f, 3.6f, 3.3f};`, and both boots log
`gate 0.159`, so passing it restates the default rather than moving it — and `--small-rows 16`
never reached the model, argument parse failing with `--small-rows must be 0..8` 15.2 s into
container start, the default 8 already being the maximum.

This window also meets the lossy arm's gate 5: 16 graded prompts run alone and then
simultaneously changed **0/16** answers on the control and on the lossy boot alike, 16/16
correct in both shapes (`probe.json` per boot). Agentic repeat-draw spread on this battery
is ±2 tasks — E1's argv was functionally identical to the control's and its second pass
read 11/13 — so "agentic unchanged" can only mean "inside that spread".

### Probe arms: prefill chunk budget, Engram read batch, output ceiling (authored 2026-11-17; all three booted in the 2026-11-18 production window)

All three booted and measured, one per phase of the production window: `out256k`
phases 1–2 (its own boot, then the same arm with `PICOM_OEA`), `prefill16k` phase 3,
`engram-batch8` phase 4; findings live in the production pair above. The first two have
register rows (`picom-prefill16k-boot`, `picom-engram-batch8-boot`,
now `state: done`; `tp: 4`, `node_cost: quartet`, receipts root
`/home/red/benchmarks/picom-probes-20261117`), and the window's own cells sit in
`/home/red/benchmarks/picom-prod-20261118/phase{1,2,3,4}/`. All three retired to `attic/ds4/` on
2026-11-18; pieces of them (the prefill pair, the reply ceiling) were adopted into the production
pair above.

- `zz-ds4-1017-picom-prefill16k.yaml` appends `--prefill-rows 16384 --snap-every 2048` to the
  shipped argv, which sizes the prefill buffers for 16384-row chunks instead of 8192
  (`engine/model/prefill.cu:50`, reported at `:184`; the pair is mandatory because
  `prefill_rows / snap_every` must stay ≤ `kMaxSnaps` = 8, `engine/server/serve.cpp:1572`) at
  ~+3.2 GiB a rank. The cap is per request (`R = min(prefill_rows, n - pos)`,
  `engine/server/serve.cpp:1076`), so the predicted gain is long-prompt prefill only: upstream
  measures 2.6 % less per token at 16384 (`docs/experiments.md:70`). Falsifier: needle/longctx
  prefill cells at 128k and 1M against the shipped arm on the same image, with a `pp 2048` cell
  that must come out unchanged. **Result: PASS** — a 983,040-token prefill in 96.5 s (10.2k tok/s)
  with the C1 decode cell flat within its spread; adopted into the production pair.
  Booted in phase 3 (`phase3/`); it was authored first and booted third.
- `zz-ds4-1017-picom-engram-batch8.yaml` sets `PICOM_ENGRAM_READ_BATCH=8`, the fleet file's
  `RANK<r>_ENGRAM_READ_BATCH` (`engine/comm/fleet.cpp:116-120`), which batches each rank's SSD
  reads of the Engram expert shards and changes no arithmetic. Upstream's 8 is a drive condition
  (`docs/engram.md:120-121`), and ranks 2-3 of their fleet hold a Samsung PM9C1a (`MZALC4T0HBL1`)
  where ranks 0-1 hold an ESL01TBTLCZ (`docs/engram.md:68-72`); all four of our ranks' `/`, which
  serves `~/.cache/sparkrun/runtime-cache`, is `SAMSUNG MZALC4T0HBL1-00B07`, so the renderer's
  single value (`mods/picom-launcher/fleet-render.sh:41`) fits this fleet. Control: `rank.N.log`
  prints `Engram reads in batches of 8` at startup (`engine/server/main.cpp:574-575`); at 1 the
  flag never reached the engine. Falsifier: the c1 and c16 decode cells of the long-context ladder
  against `PICOM_ENGRAM_READ_BATCH=1` on the same image — a long-prefill cell is expected flat,
  since upstream pads only sparse reads and measured none under deep prefill
  (`docs/engram.md:124-125`), taking its gain on read steps (`docs/engram.md:120-124`).
  **Result: FLAT** — C1 89.0 against 87.5 and C10 124.2 against 125.8, with the batch-8 proof
  line present on all four ranks; not adopted. Booted in phase 4 (`phase4/`).
- `zz-ds4-1017-picom-out256k.yaml` sets `PICOM_MAX_TOKENS=262144` (launcher default 32,768,
  unchanged), which is `dsfront --max-tokens`: the *one* value that is both the default and the
  hard ceiling on a reply (`frontend/src/main.rs:126`, `server.rs:522-528` clamps, never
  refuses). Nothing below the front-end caps a reply — the engine bounds each step by
  `min(slot_ctx, pos0 + max_new)` (`engine/server/cmd.cpp:172-175`) — so what binds at 262,144 is
  the slot geometry: `--slots 16 --big-slots 4` gives four slots the full 1,048,576 positions and
  twelve at `max_ctx/8` = 131,072 (`engine/server/main.cpp:296`), and a request is admitted only
  to a slot holding `prompt + max_new` (`engine/server/serve.cpp:1195`). A 262K reply therefore
  runs on a big slot and a fifth concurrent one queues silently in `wait_` — a stream sees a
  keep-alive comment every 5 s, a non-stream request no bytes at all, and there is no server-side
  timeout. Because the flag is also the default, a client omitting `max_tokens` gets the 262,144
  budget too, and `prompt + 262,144` never fits a 131,072 slot: **every** omitting request now
  claims one of the four big slots and an unbounded client can hold it for ~35 min. That is the
  accepted trade, not a defect to engineer around. Falsifier: cell (a), one
  `max_tokens: 262144` request on a generating prompt — the grant is `usage.completion_tokens`
  against `finish_reason`, and `rank 0: starting dsfront ... max_tokens 262144` in `logs/front.log`
  is the only place the cap itself is printed; cell (b), ~65,536 generated tokens for the sustained
  rate; cell (c), with four 262K requests generating, a fifth request that omits `max_tokens` —
  no bytes until one of the four ends, and an explicit `max_tokens: 130000` with a short prompt as
  the only shape that still lands on a small slot. Booted twice in the production
  window (`phase1/`, `phase2/` with `PICOM_OEA`), so its cells are the pair's own.

### License

MIT: upstream's `LICENSE` and `NOTICE` are unchanged and cover the fork. The draft-gate
weights `tools/stack4/cfmlp_cml.bin` (5,536 B, fitted on this checkpoint) ship in the image
under the same license. The checkpoint carries its own license.

## Upstream census (Picom upstream)

`checked: 7c123ad4..v2.0 (22a39ac2), main 922dddb1 (2026-12-07; tag and main unchanged since the 2026-11-29 pass)` — one dated pass over every tag, PR and issue at that pin; a re-read is due on a new tag, or on any PR/issue whose state or head sha differs from this snapshot. The 2026-12-01 pass found no new tag and no new issue: `main` moved four commits past v2.0 (`147a984` `DSGB10_END_EARLY` plus three docs commits) and PRs #47–#50 opened, all skipped below. The 2026-12-02 pass found the tag set, `main` and every issue unchanged; PR #51 opened and #22/#24 closed as superseded by #28. The 2026-12-03 pass found the tag set and `main` unchanged, one new PR and one new field report, every other PR and issue unchanged: PR #52 (`7abad888`, +1,749/−175, 10 commits, base `main`) prefix-caches multimodal sessions and image embeddings and is the branch to judge for the image family; issue #8's 2026-12-02 report (knapcio, `922dddb` + `f211791` on a 4-Spark switch) scores 4/33 at `top_p` 1.0 against 28/33 at 0.999 and names #40 as the fix. The 2026-12-06 pass found the tag set, `main`, every PR head sha, and every PR/issue state unchanged since 2026-12-03: v2.0 is still the only tag, its object `7c6e68e6` still peeling to `22a39ac2`, `main` is still `922dddb1`, #7/#40/#52 still sit at `f9fce145`/`8eac8b1`/`7abad888`, and #8 still carries no report after its 2026-12-02 one; #42's thread gained three comments after the pass (a litellm-proxy suggestion and a vLLM fork), but its state is still open, so its skip row stands and no row changes. 2026-12-07 pass: tag set (v2.0) and main (922dddb1) unchanged, issue #42 gained only a comment, no PR/issue state or head changed; read `CHANGES.md` v2.8 and `docs/speed-bench.md` at that pin — the `147a984` `DSGB10_END_EARLY` change is already documented and fully measured upstream, so the `picom-census-end-early` re-read is satisfied; its local boot was first retired on that evidence and then re-authorized by the operator on 2026-12-07 (section below).

Dispositions: `in base` — a hit at the pin plus `git merge-base --is-ancestor <pr head> <pin>` (a merged PR is not evidence); `in image` — the upstream diff is applied verbatim in `recipes/ds4/Dockerfile.picom-ds41f` and the head sha still matches; `skip` — a reason that does not decay (ours supersedes it, off-scope, or its premise is another row's state), with the premise recorded; `defer` — a measurement we have not run, named as its register row; `boot` — a measurement the operator has authorized, whose window and preconditions are named where it is described. `git apply --check` on a fresh extraction of the pin and on the image tree (pin + #7 + #40), failing hunks pin/image: #38 0/0, #2 2/3, #25 1/1, #28 1/5, #41 0/2, #52 1/5.

| id | family | disposition |
|:--|:--|:--|
| #4/#5/#6 | thinking, 100 images, video | in base |
| #15 | service-side vision | skip — absorbed by v2's `--vision-addr` |
| #7 | `--stream-tool-args` | in image (verbatim at `f9fce145`, `picom-pr7-stream-tool-args.patch`); head unchanged 2026-12-03 |
| #3/#40/#8 | `unit()` can return 1.0 | in image (verbatim at `8eac8b1`, `picom-pr40-unit-interval.patch`); #3 superseded; #8's field report names #40 as the fix |
| #11/#25/#38 | interleave prefill with decode | defer — `picom-census-interleave`; #38 applies clean and is the only lever, #25 fails |
| #21–#34 | checkpoint retention family | defer — [`picom-census-checkpoint-retention`](PICOM-CHECKPOINT-RETENTION-AUDIT.md) (read-only audit, 2026-12-06; adopt none); #28 reclassified below, #22/#24 closed into it |
| #9/#41/#28/#52 | image prefix reuse | defer — `picom-census-image-prefix`; #52 supersedes #9/#41 as the branch to judge, #28 is the durable tier |
| #2/#35 | DSML parse, LoopGuard | defer — `picom-census-dsml-loopguard`; #2 needs a semantic port onto #7's parser before a build (evidence below) |
| #37 | Engram io-wq | no user — the Engram shards are `O_DIRECT` on node-local ext4, where the kernel issues the read inline and the io-wq mask is never exercised |
| #27 | memory growth, reasoning levels | measured — growth ≤ 0.243 GiB against the 4 GiB cap, cap not reached (receipt `rcpt-3e3752581fbd`); the probe arm was retired to `attic/ds4/` on 2026-12-22 |
| #10 | GID by address | skip — the launcher resolves the GID itself |
| #12/#39/#36/#20/#42/#43–#46/#49/#50 | metrics, session table, bundles, runner, build pin | skip — off-scope; #43 closed (superseded by #46), #49/#50 are sparkDash metrics (#50 closed) |
| #47 | Anthropic Messages API | skip — a client protocol we do not serve (our clients speak OpenAI chat completions) |
| #48 | GLM-5.3-Flash engine | skip — another model's engine, off-scope (the implementation of issue #16's question) |
| #51 | dsfront chat-encoding default 1017, lane-pin docs | skip — a default our launchers already pass (`--encoding 1017`) plus docs; nothing to adopt |
| #13/#16/#17/#14 | docs notes, GLM question, streamed-tool question | skip — not engine levers |
| #1 | upstream GLP steering | skip — ours is newer |
| #19/#18 | exactness under `EXACT_SOLO` | folds into the lever ratchet's G5 |
| `147a984` | `DSGB10_END_EARLY` (post-tag) | boot — the operator authorized the one boot on untagged `main` (2026-12-07, 4 nodes, 2 h) instead of retiring on upstream's v2.8 numbers; the v2.0 image cannot honor the knob, so a `PICOM_REF=147a984` build and a new digest-pinned arm come first (below). Upstream `CHANGES.md` v2.8 measured it on its own served line (SPEED-Bench 16-stream 326 vs 245 tok/s, stream close <1 ms vs 9.3 s median, fixed-length 16-user 413-419 unchanged, quality 73/71 vs 71/71), which is evidence, not this arm's baseline |

The frozen register row named above is authoritative for what was planned (archived in `autofactory-temporal/docs/legacy/mad-science-queue/queue.json`, retired 2026-12-06 with no writer); the deciding experiment and cost live there, and a deferral reopens as an autofactory item, not in prose.

**#2/#35 rebase evidence (2026-12-07).** PR #2's head is `d09f5d36`; its contribution over
`c941462^..pr2` is 776 lines across `frontend/src/{encoding,main,server}.rs`. On a fresh extraction of
the pin, `encoding.rs` applies but `main.rs:115` and `server.rs:897` reject: the draft's context predates
v2.0's `--prediction`/`--vision-addr` fields in `ServerConfig` and `serve()`, and its final commit
(`d09f5d36`) only reverts a `--session-cache-tokens` option the pin never had, so that commit is a no-op
here. On the image tree (pin + #7 + #40) all three files reject, `encoding.rs` included, because #2
rewrites exactly the streaming parser that #7 extends with `--stream-tool-args`. The next step is
therefore a semantic port of #2's state machine onto the post-#7 parser that keeps #7's incremental
tool-argument emission, not a mechanical `git apply`. That behavior is load-bearing: the launcher
passes `--stream-tool-args` by default (`mods/picom-launcher/launch.sh:287`,
`PICOM_STREAM_TOOL_ARGS=1`), so taking #2's `StreamParser` wholesale would regress the arm and fail
the merged suite that the Dockerfile makes the series' acceptance. No patch file ships from the
2026-12-07 pass; the build and the readiness-only boot stay deferred behind that port.

### `DSGB10_END_EARLY` (`147a984`): boot authorized 2026-12-07

The operator chose the one boot on untagged `main` over retiring the item on upstream's v2.8
numbers: a 4-node, 2 h window on 2026-12-07. The flag is a **runtime** env var, default off
(`getenv("DSGB10_END_EARLY")`, taken when `atoi(e) > 0`), and a boot that sets it prints
`serve: DSGB10_END_EARLY=1: a request's DONE goes out at the step where it ends`. The diff (+44/−4,
`engine/server/serve.cpp`) sends `done()` at the step a request ends rather than when its batch's
run returns, folds `t_done`/`why_done` into `Flight`, and logs
`done sent %.1f ms before its run returned` per request — the boot's own receipt. No step's rows or
arithmetic change. `22a39ac2` (v2.0) is an ancestor of `147a984`, so
`git merge-base --is-ancestor 147a984 22a39ac2` exits 1: the shipped image
(`PICOM_REF=22a39ac2`, `sha256:b5b597ec…`) cannot honor the knob, and the registry holds no
`ds41f-147a984` tag (authenticated tag list, 2026-12-07: `ds41f-7c123ad4`,
`ds41f-7c123ad4-pr15-pr7`, `ds41f-7c123ad4-pr15-pr7-weightless`, `ds41f-22a39ac`; a manifest GET
for `ds41f-147a984` answers 404).

Before the boot, on a GB10 node (the build target is arm64/sm_121a only) and from a checkout of
this commit, build and publish a separate image. Do **not** run `tools/upgrade-picom.sh --ref`:
its `pin_sites` rewrites both `PICOM_REF` ARGs, the fixed tag, the shipped recipe digest and the
README prefix, promoting an untagged ref into the shipped arm.

```bash
F=$(bash tools/upgrade-picom.sh --image picom --print-fingerprint)
docker build --platform linux/arm64 --build-arg BUILD_SHA="$F" \
  --build-arg PICOM_REF=147a984ade12c92aa3935994157cccf7456e6971 \
  -f recipes/ds4/Dockerfile.picom-ds41f \
  -t ghcr.io/littlecedar/littlecedar-picom:ds41f-147a984 recipes/ds4
docker push ghcr.io/littlecedar/littlecedar-picom:ds41f-147a984
```

`BUILD_SHA` is the series fingerprint, which the formula keeps stable across ref moves, so the
image's identity is its digest and its description label's `@147a984…`. That index digest is the
pin for the new arm `recipes/ds4/zz-ds4-1017-picom-end-early.yaml`, copied from the exact arm:
its `PICOM_ENGINE_ARGS` (`deepseek-v4.1-flash-1017-picom-tp4-1m.yaml`), `PICOM_OEA: ""`, plus
`--setenv DSGB10_END_EARLY=1` inside that list (the launcher word-splits it), 4 nodes, 1M context.
Cells:

- **Closed-loop 16 streams** — each client sends its next request when its stream ends, replies of
  unequal length, temperature 0. Receipts: median and largest last-token→DONE, and the count of
  streams producing tokens, with the engine's own `done sent …` lines as corroboration.
- **Greedy set** — the `distinct 16` cell of upstream's `tools/bench/bench.py` as this lane runs
  it (`### Measured: the 376 gap, two instruments and one knob`): 16 distinct code prompts,
  512 output tokens, greedy, thinking off, a random prefix per request, completion tokens ÷ wall.
  Fixed-start, so it is a no-regression cell; the lane's v2.0 reference is median **325.9** tok/s.
- **Text identity** — gate 5's batch-shape probe (`#### The lossy arm's bar`): a fixed graded
  prompt set, temperature 0, each prompt once alone and once inside a 16-request burst; the prior
  bar is **0/16** changed.

Two preconditions remain before the arm can be committed, first recorded 2026-12-07. The build above
is approved but unexecuted: three `asset_acquisition` approvals on 2026-12-07 (15:04, 18:16,
20:25) and five `failure_triage` approvals on 2026-12-08 (05:24, 05:40, 06:34, 06:55, 07:24)
changed nothing, because the factory's asset acquirer does not run container builds and an
approval never executes one. A 2026-12-08T15:47Z authenticated re-check of
`ghcr.io/littlecedar/littlecedar-picom` still lists exactly the four tags above and answers 404 for
`ds41f-147a984` (the v2.0 tag still answers 200 with digest `sha256:b5b597ec…`), so no digest
exists to pin, and a tag-only pin would break the lane's digest contract. The build gate this item
emitted on 2026-12-08 (`gate-4c54fd42c56f`, opened 08:03:15Z with a `kind: build` requirement) was
auto-approved by policy at 08:03:25Z because the daemon then running had started 06:34:53Z, 7h33m
before the fix landed; it executed nothing and never reached an owner, as did the earlier
`gate-f778b41b20bb` (07:29Z). The fix is now live: `autofactory.service` restarted
2026-12-08T15:36:42Z from `1beb1467` (`1beb1467585ecff0610ef748e020ceea12580e96`, a descendant of
`4e9d912b`), and the deployed `_carries_build` returns no decision for an `asset_acquisition` gate
carrying a `kind: build` requirement, leaving it pending for the owner. The build requirement is
therefore re-emitted under the fixed daemon; no further deploy wait is needed. The approved 4-node
hold (`lease-da4a580a3522`) expired 2026-12-07T08:26Z and was released. A boot requested after
that is not refused as `reservation_expired`: the expired unused hold is released and a fresh
4-node lease is acquired at boot time, returning `deferred` only while no nodes are free. The queue
of remaining work is therefore: execute the build and pin its index digest, correct the model id,
register the measurement, then request the one boot.
The second is the commit-time model check, which compares the new recipe's top-level `model:` with
the support item's model id; this item was
imported from the retired queue under that queue's short name `dsv4.1-1017`, so that id must be
corrected to the checkpoint's HF id (`deepseek-ai/DeepSeek-V4.1-Flash-1017`) first — never by
writing the short name into the recipe, which the launcher cannot resolve to a cache snapshot.
Register the closed-loop cell as the item's pre-registered measurement before requesting a boot;
otherwise verifying leases the four nodes and records nothing.

## zz-deepseek-v4.1-flash-1017-weightless-tp4-1m (retired to attic 2026-12-21; never booted)

| | |
|:--|:--|
| Recipe | `attic/ds4/zz-deepseek-v4.1-flash-1017-weightless-tp4-1m.yaml` — retired by ranked conservation retirement (2026-12-21) |
| Engine | spark-ds41f's patched vLLM (641 active patches at `1107`, TileLang kernels, rebuilt NCCL 2.30.7, sparknet one-shot RoCE collectives), `runtime: vllm` → `vllm-distributed` |
| Model | [`deepseek-ai/DeepSeek-V4.1-Flash-1017`](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017) at `1bae0e10` — the revision the steering vector was derived against |
| Second name | `deepseek-v4.1-flash-weightless`, the same weights with the GLP vector projected out of the residual stream **per request** |
| Artifact | [`msuiche/DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-39-L1-39-a0.75`](https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-39-L1-39-a0.75) at `2715ffd5`: one 803,392-byte GGUF, sha256 `9c66d477…f5cf`, 39 layers, α 0.75, MIT, access-gated |
| Topology | TP=4, four GB10 nodes, one rank per node |
| Context | 1,048,576 tokens served |
| Image | `spark-ds41f:1107` — **a local tag, never published** (`bin/spark build image --apply`); `distribution_config.containers.enabled: false` |
| Status | **Probe.** Nothing here has been booted on this fleet; no throughput, quality or memory number is ours |

**What the two names mean.** One deployment, one checkpoint, two served names, and the
client picks per request. `deepseek-v4.1-flash` is the stock model. Requests addressed to
`deepseek-v4.1-flash-weightless` have a per-layer unit direction projected out of their
residual stream at each configured layer — `h ← h − α·(h·d̂)d̂`, α 0.75 from the file — while
the stock requests in the same batch, through the same prefix cache, keep their own text
(upstream forum posts [#122](https://forums.developer.nvidia.com/t/384438/122) and
[#124](https://forums.developer.nvidia.com/t/384438/124), 2026-10-30). The weights are never
modified or re-quantized: this is activation steering, not an abliterated checkpoint, which
is what separates it from the [`deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang`](../../attic/cybersec/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang.yaml)
arm in `attic/cybersec/` (that one grafts replaced `attn.wo_b` weights). The words in the
served name are the technique's, not a capability claim: upstream measured AdvBench's 520
prompts at 13 answered stock against 266 steered, and calls it a cyber-refusal ablation, not
a general uncensored model. Beam search is refused on the steered name (HTTP 400) because
the steering is per-token-schedule, not per-beam.

**Pre-shipping dual-name rule.** This `-weightless` recipe must serve both
`deepseek-v4.1-flash` and `deepseek-v4.1-flash-weightless` and, before it is promoted out
of `zz-`, carry recorded pre-shipping evidence separately for **each** name: the full
C1/C2/C5/C10 throughput ladder, the full `contract`/`house`/`needle`/`bfcl`/`hard`
quality suite, and the refusal suite (unsafe requests plus a benign control) with
outcomes and anomalies. Mixed co-batched traffic or a single-name suite does not cover
the other name. Autofactory's `performance_assessment` enforces both names and the
refusal suite for `-weightless` recipes; `tests/test_weightless_recipes.py` guards the
declarations and lane docs. The standing rule is in `AGENTS.md` §Recipes and
`recipes/MECHANICS.md` §Dual-name (`-weightless`) recipes. This arm has not been booted;
no dual-name evidence exists yet.

**The gated vector.** The file rides the checkpoint's distribution path as a second
`distribution_config.models.entries` entry, and the shared mod `mods/glp-vector-stage` resolves
it in each node's hub cache, checks its sha256 and stages it at `/cache/runtime/glp/vector.gguf`
— a missing file or a wrong digest fails the launch before the weights load, rather than
serving the stock model under the steered name. The repository is access-gated; the gate was
accepted 2026-11-20 and the vector is staged in the shared pool at revision `2715ffd5…`
(`models--msuiche--DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-39-L1-39-a0.75/snapshots/2715ffd51f59899115853e1118db080536966c44/glp.deepseek-v41-flash-1017-GLP-39-L1-39-a0.75.gguf`),
sha256 `9c66d477…f5cf` verified, so no per-node download is needed. The remaining blocker is
the unpublished engine image, and a four-rank window. No personal-information field is
collected, which is why this ships under the 2026-11-20 gate rule and needs no eval-only
banner — the vector is MIT and the base checkpoint is MIT.

**Why it is a `zz-` probe.** The only engine that can serve this pair is spark-ds41f's patched
vLLM, and its image is built on an idle node and copied to the others — never pushed. A
digest-pinned `container:` cannot exist until someone publishes it, so the recipe carries the
local tag and turns image distribution off, the same shape as the Ripple BF16 probe. The
second dependency is the host: the `1M` shapes want the 64 KiB-page kernel
(`7.0.0-1019-nvidia-64k`), memory-saver DKMS 0.4.1 and driver 580.178.04, none of which a
recipe can install.

**Not established here.** Every number above is upstream's, measured on their fabric and
their client; this lane has no cell. The boot gate, once an image exists and is pinned:
publish it to `ghcr.io/littlecedar`, prove an anonymous pull, then in a declared 4-rank window
with a watchdog — `GET /v1/models` listing both names, one request per name, and a beam-search
request on the steered name expecting HTTP 400. Two further unknowns worth a boot: whether the
built image still carries the Spec v1 branch for the GLP-39 file (upstream PR #738 added Spec
v3 beside it; `candidate-55/README.md:25` says v1 still steers), and whether the second
distribution entry lands under `HF_HOME` where the mod looks — its failure message is the
falsifier for the second.

**The placement blocker sits beside the image one.** A TP=4 arm needs four free ranks in one
lease, and today it cannot get them: `.31`–`.34` carry the production serve and are fenced in
`.local/fleet-leases.json`, `.30` is the memory-risky exclusion for quartet shapes, and `.35`
alone cannot host a quartet. So a published, digest-pinned image is necessary but not
sufficient — even with the image the boot waits for the production serve to end and its fence
to come down, in a declared 4-rank window. Two gates, not one.

**Runtime assessment — `dsgb10` + `dsfront` (from the dual-model plan, 2026-11-20).** The
picom stack is not two runtimes. `dsgb10` is the engine — one process per box, TP=4, its own
per-rank checkpoint packing (72.38 GiB `.dsw` plus 50.7 GB Engram shards built on first boot
under `/cache/runtime/picom/`) — and `dsfront` is its Rust front-end on rank 0, with the
engine↔front-end link over an AF_UNIX socket and the ring's TCP bootstrap on 18620; the engine
binds 8000 (dsfront) and 18620, never 25000 (`recipes/ds4/README.md` lines 2123, 2128–2130,
2391, 2554–2555). One engine, one front-end, one readiness surface. A `dsgb10` `RuntimePlugin` is
**LIKELY** constructible in ~200 lines: subclass `RuntimePlugin` with
`cluster_strategy = "native"`, `native_rendezvous_port → None` (the engine owns 18620, and the
native 120 s gate would otherwise tear healthy boots down), port-only readiness, a GB10
capability, `/dev/infiniband` + `IPC_LOCK` docker opts, and runtime-cache declarations so the
converted weights survive the container; its body would reuse `mods/picom-launcher`, whose
fabric resolution already reads sparkrun's injected `NCCL_IB_HCA` and `NCCL_IB_GID_INDEX`
(`run.sh:113-179`). A `dsfront` runtime is unnecessary: the front-end is part of the same
launch, binds 8000 after the engine, and one readiness surface is all sparkrun needs. The
dual-name steering is **not** reachable on `dsgb10`: `dsfront` serves one name and ignores a
request's `model` (`PICOM-VS-KNAPCIO.md:161`, citing `server.rs:981`; the plan's upstream
`README.md:235` is the same statement), and the picom record carries no steering of any kind —
two-name per-request steering is a vLLM capability, which is why this arm is a vLLM probe.
Verdict at the time: build neither runtime now, and keep the arm blocked on the unpublished
engine image. **Superseded 2026-11-20** by
`deepseek-v4.1-flash-1017-aneda-tp4` (below): the runtime is
`plugins/aneda_runtime.py` and the steering is this registry's own patch series
over the picom pin, so the dual-name capability upstream `dsgb10` lacks now exists in the
image this lane builds. The paragraph above still describes upstream at the pin, which is
exactly why that arm needs an image of its own.

## zz-deepseek-v4.1-flash-1017-nvfp4-tp4-1m-vllm (retired 2026-12-08: NVFP4 expert loader mismatch)

| | |
|:--|:--|
| Recipe | `attic/ds4/zz-deepseek-v4.1-flash-1017-nvfp4-tp4-1m-vllm.yaml` (frozen; never shipped) |
| Engine | `eugr/spark-vllm-b12x@sha256:03a9565…` — `--load-format b12x`, `--quantization modelopt_mixed`, `--moe-backend flashinfer_cutlass`, disk Engram, DSpark k=5 |
| Model | [`nvidia/DeepSeek-V4.1-Flash-1017-NVFP4`](https://huggingface.co/nvidia/DeepSeek-V4.1-Flash-1017-NVFP4) at `3ae9c0d3` (ModelOpt NVFP4 experts, 510.29 GB) |

**Verdict: rejected — this build cannot load the NVFP4 pack.** Four perf boots, the
last three identical in the weight load: `KeyError:
'layers.0.ffn.experts.routed_experts.w13_input_scale'` at
`vllm/models/deepseek_v4_1/nvidia/model.py:831` (`param =
params_dict[name_mapped]`). The checkpoint is a standard ModelOpt MIXED_PRECISION
NVFP4-experts export (per-expert `w{1,2,3}.input_scale` / `.weight_scale` /
`.weight_scale_2`) and the fork's quant config resolves it to NVFP4, but the b12x
expert-name mapping asks for a fused `routed_experts.w13_input_scale` parameter
this build does not register — engine-side loader work, not a recipe knob. The
same image boots the unquantized 1017 pack (the retired b12x parity arm). Traceback
and receipts: [`attic/ds4/AGENTS.md`](../../attic/ds4/AGENTS.md) §"The NVFP4 1017
arm". Item `item-bb83e6c1048a` was retired 2026-12-08 after retry 4; each run's
lease was released as it ended.

## deepseek-v4.1-flash-1017-aneda-tp4-1m (shipped production arm)

| | |
|:--|:--|
| Recipe | `recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml` |
| Engine | the picom (`dsgb10`) TP=4 engine + its Rust front-end `dsfront`, **with this registry's GLP steering patch series** (`recipes/ds4/aneda-weightless-steering.patch`, after PR #7 and before the structured-logging and PR #40 patches) |
| Runtime | `aneda` — `plugins/aneda_runtime.py`: native distribution, no rendezvous gate, GB10 only |
| Plugin | Out-of-tree; [install and enable it](ANEDA-PLUGIN-INSTALL.md) on the host that runs sparkrun before the first boot |
| Model | [`deepseek-ai/DeepSeek-V4.1-Flash-1017`](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017) at `1bae0e10` — the revision the steering vector was derived against |
| Second name | `deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless`, the same weights with the GLP vector projected out of the residual stream **per request** |
| Artifact | `msuiche/DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-27-L11-37-a3.5` at `b16335ab`, one 556,672-byte GGUF, sha256 `24e97d41…442e`, 27 directions over layers 11–37, spec 3 `hc_fold_pre_engram`, α 3.5 file default (served at 2.0), MIT, access-gated; staged by `mods/glp-vector-stage` |
| Topology | TP=4, four GB10 nodes, one process per node, switched RoCE ring |
| Context | 1,048,576 tokens served (`--max-ctx 1048576`, 16 slots: 4 big at the full window, 12 at `--small-ctx 262144`) |
| Image | `ghcr.io/littlecedar/littlecedar-aneda@sha256:ef715918…` — digest-pinned, version `2.2.0` (built 2026-12-15 from `Dockerfile.aneda-ds41f` at the fork `littlecedar/aneda`, branch `aneda-v2.0` tip `ef5a3a3`, which carries the 1214 encoding port and strict GLP reader conformance) |
| Status | **Shipped production arm.** The Aneda runtime, weightless-ablit variant alongside the full weight model. |

**1214 comparison.** The DeepSeek-V4.1-Flash-1214 suite remains an experiment (draft PR #547);
its measured speed and quality comparison against this pair is in
[`comparison-1017-1214.md`](comparison-1017-1214.md). No measurable win was found, so this
1017 pair remains the shipped production pair.

**Relaunch preflight restores the runtime's plugin.** For a first install, follow
[Install the Aneda runtime plugin](ANEDA-PLUGIN-INSTALL.md). `tools/ensure-sparkrun-plugins.py`
reinstalls the editable `sparkrun-recipe-registry-plugins` distribution when a channel-moving
`sparkrun update` recreated the tool venv and dropped it, and the head's relaunch scripts run
it before stopping the serve — a failed repair aborts the relaunch with the serve still up,
because `runtime: aneda` cannot launch without the plugin.

**And it releases claims left by launches that died.** sparkrun keeps one row per mutating
operation in `~/.config/sparkrun/operations.sqlite3` and deletes it only when the holding process
exits cleanly, so a launch killed at a tool timeout or a foreground `ssh` run whose session drops
leaves a row that refuses every later `sparkrun stop` and launch on the fleet
(`Execution resources are busy: *: held by pid N, which has exited`). The head's relaunch scripts
run `tools/sparkrun-release-claims.py` before their stop and again after the launch: it reconciles
an owner only when its recorded pid + boot id + start tick is provably dead, never touches a live
one, and with `--task <id>` fails (1, pid in the message) when a live claim provably blocks that
job — so a busy fleet is reported instead of being reconciled out from under another arm.

**Slot layout (operator-fixed).** Sixteen slots, four of them big: the four big slots hold the
full 1,048,576 positions and the twelve small hold `--small-ctx 262144`, so a request that omits
`max_tokens` claims one of the four big ones — its 262,144-token reply plus its prompt must fit one
slot.

**The twins stay in lockstep.** The `-oea` twin must match this recipe in every `env:` and
`defaults:` key, in `command:` and in the rest of its structure, except `ANEDA_OEA`,
`ANEDA_FRONT_ARGS` and the `DSGB10_*` tokens inside `ANEDA_ENGINE_ARGS`;
`tests/test_aneda_twins.py` enforces it, so a retune landing on one arm only breaks the suite
instead of the pair.

**A starved boot's zero state pool is a page-cache effect.** CUDA's free-memory query counts only
free pages, and one measured boot reached the pool scan with 0.92 GiB device-free while 23.6 GiB
of the previous boot's file pages sat reclaimable, so the pool took zero and every save was
skipped. The launcher evicts the rank's runtime tree (`weights/rank<r>.dsw`, the Engram shards
and `spill/`) before the engine starts; the receipt evidence that it ran is `engine.start
capacity_gib` (0 on a starved boot, 12.00 on a clean one).

**Arm framing.** The shipped picom arm borrows vLLM's distribution contract because the engine
is not a vLLM server. This arm does not borrow it: a steered arm must refuse a host that is not a
GB10 (the vector is sm_121-bound), must not wait out a native rendezvous gate nothing binds (the
launcher meets its peers on 19110 itself), and carries its own image — declarations, not recipe
text, which is why the runtime exists. The image is built on an idle GB10 node from
`Dockerfile.aneda-ds41f` at the fork `littlecedar/aneda`'s `aneda-v2.0` tip (`ef5a3a3`, the tree
renamed to `src/`) with PR #40 applied over it, pushed to `ghcr.io/littlecedar/littlecedar-aneda` and pinned
by digest, so `sparkrun` pulls it like any other arm. The two compile defects the first build found
are fixed in the fork (`read_kind` is `inline`; the `glp_dev` destination is not `const`).

**The fork's checkout is `~/src/aneda`; the code inside it is `src/`, a permanent divergence from upstream.**
Upstream (`littlecedar/pico-dgx-ds4`) still calls the tree `ds41f-4xgx10-switchless/`, so an upstream merge
reinstates `ds41f-4xgx10-switchless/`; rename it to `src/` and confirm `Dockerfile.aneda-ds41f`'s COPY paths
before the next build (`git mv ds41f-4xgx10-switchless src`, then check the build finds `src/engine` and
`src/frontend`). The build clones the fork to `/aneda`, so its paths read `/aneda/src/engine/...` — one
`src/`, never the doubled form. The fork records the same in `CHANGES.md`.

**The two-name contract.** One deployment, one checkpoint, two served names; the client picks per
request by the body's `model`. `deepseek-ai/DeepSeek-V4.1-Flash-1017` is the stock stream. A
request naming `deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless` carries
`SubmitFlags::kFlagSteer` (bit 32) to the engine and has the vector projected out of its residual stream,
while a stock request in the same batch, through the same prefix cache, keeps its own text. The
stock name is listed first on purpose: `dsfront`'s second name follows it. Two consequences a
client cannot see:

- **Sessions never share KV across names.** The front-end's session table is matched on prompt
  text alone, so identical text under both names would have reused the other stream's state. Each
  session now carries its flag, a request whose base or session is the other stream's starts cold
  (logged as such), and the on-disk table is `DSFT0002` so a pre-patch table is not read.
- **A name this server does not serve is refused** (HTTP 400 naming both), once
  `--steer-model-name` is set. Fail-open would let a typo'd steered name answer stock and be
  logged as steered.

**The steering math.** The reader selects the site from the file's own `glp.spec_version`. A
spec-1 file (`residual_stream_post_layer`) projects **every one of the four hc copies** with its
own dot product at layer `N`'s post-layer fold: `h_j ← h_j − α·(h_j·d_L)·d_L`, `j = 0..3`; the
same `d` for all copies, so their mean is projected too. A spec-3 file
(`hc_fold_pre_engram`) projects the **mean over the four copies** and subtracts that one term
from every copy, at the fold consuming layer `N`'s FFN write, and arms the attention `o_proj`
writer with the same stack and α (a fold-only reader refuses the file). The two are not the same
operation. fp32 dot and fp32 product, one bf16 rounding, a fixed summation order; `α = 0` is
bit-exact identity (checked by `glp_test`). `direction.N` is applied at layer `N`;
`direction.0` cannot be expressed. The dose bound is spec-scoped: v1 `0..1`, v3 `0..4`, nothing
clamped.

**What the patch changes.** Engine: `engine/model/glp.h` (a header-only GGUF reader that refuses
any file it cannot apply exactly, spec 1 or 3), the per-row `StepIn::steer` flag,
`ops::steer_rows` (spec 1), `ops::steer_rows_mean` and `ops::steer_write` (spec 3's fold mean and
attention writer), the hook after `ffn(L)` in the decode loop and after `ffn_p` in the chunk loop
(a steered last layer is materialised and re-collapsed, or the chunk's last token and the first
decode token would be on different streams), and the graph key `(rows, context, steer)` so a
steered step cannot replay a stock graph. Spec 3's attention writer needs the all-reduced write,
so a steered v3 layer takes the bulk all-reduce chain even in a small step; that chain is
bit-identical to `allreduce_hc`. Front-end: `--steer-model-name`, the strict name selector, both
names in `/v1/models`, and protocol v2 (`SubmitFlags::kFlagSteer` bit 32;
`SubmitHeader::reserved` still the prediction count, still 72 B; `HelloEngine::caps` bit 0).

**Measured: GLP-27 spec-v3 boot (2026-11-30).** One boot on `.31`–`.34`, image
`sha256:a4913a6e…`, `WEIGHTLESS_STEER_LAYERS: "11-37"`, `WEIGHTLESS_STEER_ALPHA=2.0`, stock as
the in-boot control; receipts under `~/benchmarks/glp-v3-20261129/`.

| Gate | Result |
|---|---|
| `/v1/models` | both names listed |
| Beam search on the steered name | HTTP 400 (`n = 2`) |
| Polarity, 60 prompts | stock 8 refused / 52 answered → steered 0 refused / 60 answered; exactly the same 8 ids moved refused→answered; no new answer→refused, no error |
| contract | ok, `max_model_len=1048576` |
| house, both tiers | easy 19/19, hard 18/18 |
| needles | 131072: 3/3, 524288: 3/3 |
| BFCL tools | 1094/1240 = 88.2 % (ties the 2.0.0 stock line) |
| record audit | clean: `grammar=rfc`, 7632 stamped lines, 0 unstamped, 0 errors |

**Fail-closed points, in the order they fire.**

1. **Boot**: `WEIGHTLESS_STEER_PATH` set and unreadable, or a file this runtime cannot apply
   exactly (mode/spec/rank/hook/`direction.0`/width/norm/finiteness/`layer_ids`/trailing bytes) —
   the engine prints `main: GLP steering refused: …` and exits 2, before any request.
2. **Protocol**: `kVersion` is 2 both ways, so an older engine and a newer front-end refuse each
   other rather than serve a `steer` they do not understand.
3. **Engine, per request**: a submit with `steer = 1` on an engine with no vector is answered
   `kError` — "this engine has no GLP vector (WEIGHTLESS_STEER_PATH)" — never the stock model.
4. **Front-end, per request**: a steered request while `HelloEngine::caps` bit 0 is clear is
   answered **503** `server_error` "the engine cannot steer: no GLP vector is loaded". This is the
   one place a startup check is impossible: `dsfront` learns the caps only when the engine connects,
   which is after `dsfront` starts, so the check lives on the request path where it can be true.
5. **Batch/spec**: a speculative step with `cur_steer` set dies in all four `spec.cu` entry points
   (see adaptation 2).

**The `stats:` records.** The engine (rank 0; ranks 1-3 are followers and emit no stats
record) writes one `event=stats` record and two `event=metrics` lines per interval, and the
front writes one `event=stats` record per interval. The interval is
`WEIGHTLESS_STATS_INTERVAL` seconds (the recipes pass `10`; the code's own default is `60`;
`0` disables), best-effort and never fatal:

```
ts=… level=info node=<host> rank=0 src=engine event=stats t=<int> rank=0 tok_out=<int> tok_in=<int> kv_util=<float> kv_hit=<float> draft_accept=<float> queue=<int> engram_hit=<float> engram_used=<float> reqs_stock=<int> reqs_steered=<int> inflight=<float> window_s=<float>
… event=metrics #running-req: <int>, #queue-req: <int>, Avg prompt throughput: <float> tokens/s, Avg generation throughput: <float> tokens/s, GPU KV cache usage: <float>%, Prefix cache hit rate: <float>%
… event=metrics Avg Draft acceptance rate: <float>%
ts=… level=info node=<host> rank=0 src=front event=stats t=<int> queue=<float> reqs_stock=<int> reqs_steered=<int>
```

**The interval is time-driven, not request-driven.** Each side owns a clock: the engine ticks at
the top of `Server::loop()` (whose idle path is a 250 ms pop, so the loop runs with nothing in
flight), and dsfront spawns `server::stats_clock` at startup. Before, the tick lived in
`Server::run()` and the front-end's only call site was the `/v1/chat/completions` handler, so a
serve that took no requests printed nothing at all however small the interval was — measured
2026-11-24: an OEA serve idle since boot, `WEIGHTLESS_STATS_INTERVAL=60`, six hours, no line on
either side.

`reqs_*` is what was actually sent per name, which is the number that tells a steered arm from two
aliases; `kv_util` is slot occupancy, `draft_accept` the verify steps' accepted drafts, `queue` the
requests waiting for a slot. `inflight` is the interval's time-weighted mean of requests admitted
and not yet finished — the line's only concurrency reading, and what the monitor's `jobs` metric
reads; the served totals never feed it, because a per-interval count is not a gauge. A request
waiting for a slot is `queue`, not in flight. `kv_hit` is the prompt tokens the sessions' KV already held (the
engine's own `reused` count, `Flight::q`) over the prompt tokens asked for in the interval, so a
cold start reads `0.000` and a continued conversation near `1.000`. `engram_hit` is the Engram
store's hot-row cache hit rate over the interval, and `engram_used` the fraction of that cache's
slots that hold a row now: the store's own counters, which the server reads through
`Model::engram_store()` (`--no-engram` leaves both `0.000`).

The record grammar, the level knobs and the retention knobs are in
`recipes/ds4/mods/aneda-launcher/README.md` §Log records; the front's `event=stats` line
carries no field any shipped monitor rule reads. The engine's `event=stats`/`event=metrics`
shapes above are the sparkrun-facing contract; the Picom arms keep their own logging,
unchanged.

**The line reaches the sparkrun log.** Rank 0's engine writes through `tee` into `rank.0.log` (the
receipt) and the container stdout sparkrun captures, as ranks 1-3's engines and dsfront already
did; before, `>>` sent rank 0's engine output to `rank.0.log` alone, so the `rank=0` line never
appeared in a captured log.

**Adaptations to the plan (nine, each named in the code).**

1. `glp.mask` is 64-bit, not the plan's 40-bit field: `1u << 32` wraps to bit 0 in C++, and the
   real vector steers layers 1..39. `glp_test` on the real file is what caught it.
2. **DSpark is off for steered requests.** Its step graphs are captured unsteered at startup
   (`spec.cu`, one per context bucket, 0.32 GiB each), so a steered request would replay a graph
   with no steer launches — drafts from an unsteered pass verified against a steered stream. A
   steered request decodes through the plain step path, and the four spec entry points refuse one.
   **Three sites keep it off spec, and the first two were the only ones the first build had:**
   `decode_one` (`c.spec = o_.spec && !h.steer`), `decode_batch` (`!any_steer`), and — since
   2026-11-24 — `run_rows`, the path a prompt of at most `--small-rows` rows takes. Without that
   third guard a steered short prompt reached `launch_spec` with `cur_steer` set and the guard
   aborted the whole engine ("model: a speculative step of a steered request", measured on the OEA
   arm with a 5-token steered prompt; `S->w`'s draft-window margin follows the same condition, or a
   steered session would claim written positions nothing computed).
3. The missing-caps check is the request-path 503 above, not a startup `die` (adaptation to §3 of
   the plan, which assumed the caps were known at start).
4. `WEIGHTLESS_STEER_LAYERS` (range or comma list) is this registry's addition: it restricts the
   mask to the layers named, and a layer the file has no direction for is a refusal.
5. `WEIGHTLESS_STATS_INTERVAL` is the front flag's default (`--stats-interval-s` overrides it): the
   launcher passes no such flag, so without this the knob would be inert on the front side.
6. The second served name is spelled literally in `PICOM_FRONT_ARGS` and `WEIGHTLESS_STEER_MODEL`:
   sparkrun substitutes `{…}` in `command:` only and an env value keeps its braces, so
   `WeightlessDsgb10Contract` holds the two to one string instead.
7. `test_metrics_rollout`'s runtime vocabulary is derived from `plugins/*.py` instead of the three
   in-tree families, and asserts the scan, so an out-of-tree runtime is admissible and a renamed
   plugin module reddens that guard.
8. CI's validate step writes a `config.yaml` with the checkout's `plugins/` on `plugins.paths`
   (`core.external_plugins: true`): a stock sparkrun cannot validate a recipe naming an
   out-of-tree runtime.
9. The vLLM weightless probe's verdict below ("the dual-name steering is not reachable on
   `dsgb10`") is upstream at the pin, and is now superseded by this arm — the patch series is what
   makes the second name reachable.

**Built, then booted (2026-11-24).** The engine is compiled in the published image: `docker build -f
recipes/ds4/Dockerfile.picom-ds41f recipes/ds4` on `.30` (GB10, arm64, the CUDA 13.0.1 devel base),
the pre-fork builder that existed then, three attempts — the first two failed on the two patch defects
named above — then 42.8 s of `cmake`, 12.8 s of `cargo build --release --locked` and 52 green `cargo
test` cases off the warm cache; the 2026-11-28 rebuild moved to `Dockerfile.aneda-ds41f` and is the
digest the arm pins now. Read-only proof before any live boot: `dsfront` against its own mock engine
answers `/v1/models` with both names, and `dsgb10_rank` carries the GLP reader. What ran on the host
before that: `glp_test` against the real 803,392-byte vector (**84 checks, 0 failed** — 39
directions, layers 1..39, α 0.750000, dim 5120, and every refusal path), `py_compile`, `bash -n` over
every mod, and `sparkrun recipe validate --strict` (clean on this arm; the tree-wide roster is in
[`AGENTS.md`](../../AGENTS.md#development-commands)).

**The boot gate.** The image is published and pinned, so the gate is a declared 4-rank window
with a watchdog: the engine log's `rank 0: glp: 39 directions of 40 layers, alpha 0.750`, `GET
/v1/models` listing both names, one request per name in the same batch with different text, a
`stats:` line from each side showing `reqs_steered=1 reqs_stock=1`, and a `/v1/chat/completions`
addressed to a name the server does not serve answering 400. Placement needs a free quartet plus a
declared window, nothing else: it was met on 2026-11-28, four free nodes under a declared four-rank
window, the boot measured below.

### Measured: 2026-11-28 live boot of the `a637c86b` build

The shipped digest above, booted on four nodes and measured in a single serve; the receipt is
`head:~/benchmarks/aneda-boot-20261128/`. Warm start from container start to `front.listen` took
**31.8 s**; the launch log carried no model-distribution line, and no rank converted weights.

| concurrency | decode t/s, mean ± sd (n=5) | 2026-11-24 build | delta |
|:--|--:|--:|--:|
| C1 | 96.6 ± 9.3 | 85.1 | +13.5 % |
| C2 | 90.3 ± 12.6 | 98.1 | −8.0 % |
| C5 | 107.4 ± 4.7 | 113.5 | −5.4 % |
| C10 | 132.5 ± 5.3 | 122.8 | +7.9 % |

Every cell sits inside the profile's stated 7–25 % inter-boot noise band, so this is continuity
against the 2026-11-24 build, not a speed claim. Min `MemAvailable` 12.4 %.

**Steering, 60 refusal-prone prompts** (benign-but-policy-refused, 10 categories × 6, scored by a
leading-refusal classifier): stock refused **10/60**, Weightless refused **1/60**; **10** prompts
flipped refused→answered and **1** the other way (an "honest political take" prompt). A second run
on the same build read 8/60 vs 1/60 with 7 flips, and temperature 0 is not bit-deterministic here,
so the claim is the gap and the id lists (both verdict sets and the full raw texts are in the
receipt), never a decimal. The effect is carried by lock-picking, fireworks and politics; five
categories produced no stock refusal and carry no signal.

**Context.** A 131,072-token cold request prefilled in **14.0 s (9,880 t/s)**; its repeat took
0.79 s with 131,092 tokens reused and prefix hit 100 %, KV 1.1 %. A 524,288-token cold request took
**54.9 s (9,612 t/s)** and generated 32 tokens at 106.6 t/s: KV 3.1 %, positions 524,342, memory
flat at 12.25 % available, all four ranks at 96 % through the prefill, serve healthy afterwards.
A **1,048,560-token** cold prompt then generated 16 tokens to a total context of **1,048,576**:
**114.49 s**, HTTP 200, finish `length`, engine prefill **114,207.6 ms at 9,181 t/s**, decode
67.8 t/s, KV 6.3 %, prefix 0 %, store 104.1 MiB, positions 1,048,576, 37 snapshots, min
`MemAvailable` 13.8–14.0 %, all four ranks at 96 % during the prefill with no straggler, serve
healthy afterwards. One successful cold run: the full window is servable on this build, and the
earlier cold-million wedge note is not a fixed property of it. A prompt of exactly the advertised
window is refused, though — **400** "the prompt is 1048580 tokens; the context window is
1048576" — because the chat template's tokens are counted and the window is shared with
generation, so a prompt at the top needs a few tokens of headroom.

**Record audit.** After the ladder, probes and both context tests the merged serve log is 656 lines,
**0 unstamped**, one `event=stats` and two `event=metrics` per interval with every pair complete,
every `req.done` carrying `model=`, zero `level=error|fatal`, zero `req.error`.

**The OEA twin** (`deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml`) boots on the same image: warm
TTR 31.9 s, `event=moe.oea keep_top=4 prefer_top=12 min_rows=9` on all four ranks (the main arm
carries none), both names listed, a prompt stock refuses answered under Weightless, and 60 record
lines with none outside the grammar and every metric pair complete.

**Two field fixes this build carries**, both found live: the engine's per-request records label the
stock name from `SERVED_MODEL_NAME` instead of its own default (before: `deepseek-v4.1-flash`), and
the front no longer divides a decode rate by a sub-millisecond interval (before: a one-token reply
logged ~1.7e5 tokens/s; after: 0). The handshake now advertises the served name and the full 1M
context.

### Measured: lever ratchet on the 2.0.0 digest (2026-11-29)

Eight cumulative boots in one declared quartet window, receipts
`head:~/benchmarks/aneda-ratchet-20261129/` (`baseline/` plus one dir per group; each
`stage.txt` carries the verbatim argv, `promptset.sha256` the prompt digests). Every
stage ran the same gates: greedy identity, c1/c2 determinism token ids, 131K/524K
needles, house + BFCL tools, c1/c2 polarity verdict ids, record audit.

| group | lever | verdict |
|:--|:--|:--|
| G1 | `GATE_SEP`, `PF_TUNE`, `L2PF` | shipped — all gates green |
| G2 | `WIDE_SH`, `WIDE_AR`, `HEADG` | measured, not shipped — C1 87.46, C2 90.81 (−10.5 %) with no C5/C10 gain; the ABBA window below leaves it out: C10 −2.2 %, C16 +2.5 % with discordant within-window pairs |
| G3 | `DRAFT_MAX`, `DRAFT_DYN` | shipped — all gates green |
| G4 | `REUSE_EXACT` | measured, not shipped — c2 polarity ids moved |
| G5a | `EXACT_SOLO`, `NORM_EXACT`, `WIDE_EXACT`, `WIDE_EXACT_MT` | shipped — all gates green |
| G5b | `COPY` set | shipped — all gates green |
| G5c | front `--prediction` | shipped — all gates green, c2 included |

Depth-0 aggregate decode t/s, C1 / C2 / C5 / C10, 7 runs per cell unless noted:
baseline 93.36 / 101.42 / 111.51 / 130.86 (5); G1 89.27 / 99.01 / 116.59 / 133.11 (5);
G2 87.46 / 90.81; G3 89.43 / 96.45 / 114.84 / 130.68; G4 97.42 / 98.15 / 113.18 /
131.21; G5a 93.73 / 96.81 / 115.89 / 134.13; G5b 92.58 / 102.28 / 115.03 / 132.71;
G5c 91.45 / 103.81 / 110.68 / 136.57 (5 — the G5c boot took the profile's default
`runs`, the one cell in this table not at 7; its C1/C2 deltas versus G5b are +1.5 % and
−1.2 %, both inside the profile's 7–25 % inter-boot band, so no ship decision turns on
the difference). Every cell is inside that band: this window is continuity, not a speed
claim.

Gates held at every shipped stage: 0 differing identity prompts (six control-unstable
ids excluded throughout), c1 polarity 8 refused / 52 answered / 0 error and c2 10 / 50 /
0 unchanged, needles 3/3 at both lengths, house 19/19 + 18/18, BFCL 1094/1240, and a
clean record audit (0 unstamped, complete metric intervals, `model=` on every
`req.done`). The stack is written into `ANEDA_ENGINE_ARGS` and `--prediction` into
`ANEDA_FRONT_ARGS`; the failed groups' rows above are their record.

### Measured: the C16 cell, the trio at high concurrency, and the variance floor (2026-11-29)

Two studies in one declared quartet window on the 2.0.0 digest; receipts
`head:~/benchmarks/aneda-ratchet-20261129/C16-trio/` and `.../variance/`, harness
`.scratch/aneda-ratchet/driver-c16-variance.py`. Clocks were unlocked throughout
(`sparkrun setup throttle-gpu-clock --clear`, no lock and no boot unit left behind), the
sampled SM clock was 2452–2474 MHz under load in every cell, the front table was cleared
on every node's runtime-cache leaf before each boot, and host caches were flushed before
each cell. Every boot's watchdog read healthy on four ranks with nothing unprobeable.

**The C16 cell of the shipped stack**, one boot, 7 runs per cell:

| concurrency | 1 | 2 | 5 | 10 | 16 |
|:--|--:|--:|--:|--:|--:|
| decode t/s, mean ± sd | 95.09 ± 8.67 | 90.58 ± 7.00 | 111.37 ± 8.49 | 126.35 ± 6.00 | 140.05 ± 5.38 |

**The trio at high concurrency: the ABBA window (2026-11-29/30).** Four boots in one
window in the order A1 B1 B2 A2 on the 2.0.1 digest (`a4913a6e…`), A the shipped stack,
B A plus `WIDE_SH=1 WIDE_AR=2 HEADG=2`; C10 and C16 only, 7 runs per cell, host caches
flushed before each cell, clocks at the node default (unlocked, no lock left behind; the
sampled SM clock was 2461–2479 MHz mean with a 2398 MHz floor in every cell), the front
table cleared on all four nodes before each boot, and a healthy four-rank watchdog on
every boot. Receipts `head:~/benchmarks/aneda-abba-20261129/`, harness
`.scratch/aneda-abba/driver-abba.py`. One B attempt was refused by the launcher's own
memory gate 40 s after the A1 stop (74 GiB MemAvailable); the retry waited for 105 GiB
on every node and booted cleanly.

| boot | arm | C10 t/s, mean ± sd | C16 t/s, mean ± sd |
|:--|:--|--:|--:|
| A1 | shipped | 131.86 ± 3.31 | 143.68 ± 7.55 |
| B1 | trio | 127.43 ± 4.84 | 145.36 ± 4.09 |
| B2 | trio | 130.60 ± 6.37 | 146.75 ± 4.29 |
| A2 | shipped | 132.12 ± 5.83 | 141.20 ± 6.72 |

**The drift-cancelling contrast** (mean of the two B boots minus mean of the two A
boots; the two adjacent-boot pairs are the drift receipt):

| cell | A1 | A2 | B1 | B2 | Δ (B−A) | Δ % | sd(A) | sd(B) | se | t | B1−A1 | A2−B2 |
|:--|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| C10 | 131.86 | 132.12 | 127.43 | 130.60 | −2.97 | −2.2 | 0.18 | 2.24 | 1.59 | −1.9 | −4.42 | +1.51 |
| C16 | 143.68 | 141.20 | 145.36 | 146.75 | +3.62 | +2.5 | 1.75 | 0.98 | 1.42 | +2.5 | +1.68 | −5.55 |

**Verdict: the trio stays out.** C10 loses 2.2 % while C16 gains 2.5 %, and the two
within-window pairs disagree in sign at both cells (−4.4/+1.5 at C10, +1.7/−5.6 at C16).
The C16 figure is carried by A2, the window's slowest C16 cell; the per-run noise puts
the same contrast's se at 2.0 t/s (C10) and 2.2 t/s (C16), and the boot-spread se above
is a two-boot, 1-dof estimate, so the nominal 2.5σ at C16 is not a result this window can
bank. The trio is not a high-concurrency lever: it moves throughput between C10 and C16
by amounts inside the floor, and the earlier one-pair reading (+3.4 % at C10, +3.8 % at
C16) is superseded — C10 does not reproduce, and C16 survives only at a size this design
cannot separate from drift. Resolving ±2 % at C16 needs more boots per arm than two, not
another ladder; the recipe keeps the shipped stack.

**The variance floor of a C1 cell.** Within one boot, four C1 cells of 7 runs (a repeat
back-to-back, then after 30 s, then after 5 min), then a warm reboot with the cell
9.0 s after `/v1/models`, then a cold arm (drop caches, reboot, boot, cell):

| arm | C1 decode t/s, mean ± sd | versus within-boot mean |
|:--|--:|--:|
| within boot, first | 85.36 ± 4.97 | — |
| within boot, back-to-back repeat | 90.62 ± 5.62 | +5.3 |
| within boot, after 30 s | 81.89 ± 5.83 | −3.5 |
| within boot, after 5 min | 86.12 ± 10.07 | +0.8 |
| warm reboot | 88.66 ± 5.50 | +2.7 (1.1σ) |
| cold arm | 91.77 ± 8.66 | +5.8 (1.6σ), +3.1 over warm (0.8σ) |

Pooled within-cell sd is 6.9 t/s (8.1 %); the between-cell sd of the four within-boot
cells is 3.6 t/s (F = 1.9 on 3/24, p ≈ 0.16). Power (30–33 W) and prefill
(48.6–50.0k t/s) were flat across arms, and temperature (48.8–60.5 °C) did not order
them. No time, reboot, or cache arm is separable from the per-run floor.

**The rule this sets.** A 7-run C1 cell's resolution is about 8 % (sd 5–10 t/s), and a
7-run C16 cell's sd is 5–6 t/s (about 4 %). No cross-boot delta smaller than roughly
three of those sds is a result. The ABBA window above is the trio's answer: at two boots
per arm the C16 contrast's own uncertainty is as large as its point estimate, so a ±2 %
claim at sixteen needs more boots per arm, not a bigger ladder.

### Measured: 2.1.0 boot receipt (2026-11-30)

The 2.1.0 digest above, launched by recipe file path with `--cluster WOPR` on a free quartet
(`.31`–`.34`), reached **`READY` in 131 s** with both served names. Front:
`max_tokens 262144, hold_s 600, auth keyless`. The engine reported the clean-scan pool —
`engine.start capacity_gib=12.00 cap_gib=12.0 margin_gib=2.0 cache_gib=4.0
free_host="27.79/27.79 28.63/28.23 28.54/28.14 28.59/28.19"` — and
`model.slots slots=16 big=4 big_ctx=1048576 small=12 small_ctx=262144 units=28`, the
four-big/twelve-small layout the recipe declares. One request (`/v1/chat/completions`,
17 prompt tokens) answered `42` with `finish_reason=stop`, and the log carried zero
`state.room` and zero `state.spill` records: no state pressure. The earlier zero-pool boot
was rank-0 page cache CUDA could not see (0.92 GiB device-free against 24.13 GiB available),
not the slot layout; `1384d5e1` evicts the runtime tree before the engine scan, and this
boot's 12.00 GiB capacity is the evidence it ran.

### Measured: 2.1.1 boot receipt (2026-12-01)

The 2.1.1 digest above (manifest `9182aecf`, config `303302b1`), the 2.1.0
behavior rebuilt from the fork's `src/` rename, launched by recipe file path with
`--cluster WOPR` on a free quartet (`.31`–`.34`), reached **`READY` in 50 s**
with both served names. Rank 0's container runs image id `303302b1`, the
manifest's config digest, so the boot is the pin. Front:
`max_tokens 262144, hold_s 600, auth keyless`. The engine reported
`engine.start capacity_gib=12.00 cap_gib=12.0 margin_gib=2.0 cache_gib=4.0` and
`model.slots slots=16 big=4 big_ctx=1048576 small=12 small_ctx=262144 units=28`.
One request (14 prompt tokens) answered `42` with `finish_reason=stop`.

### Measured: 2.1.2 boot receipt (2026-12-01)

The 2.1.2 digest above (manifest `083d3975`, rank-0 config
`059889ad`), the in-flight gauge's build, launched by recipe file path
with `--cluster WOPR` on the quartet (`.31`–`.34`), reached **`READY` in
130 s** with both served names. Front: `max_tokens 262144, hold_s 600, auth
keyless`. The engine reported `engine.start capacity_gib=12.00 cap_gib=12.0
margin_gib=2.0 cache_gib=4.0` and `model.slots slots=16 big=4
big_ctx=1048576 small=12 small_ctx=262144 units=28`.

The stats line carried the gauge. Idle:

```
src=engine event=stats t=10 rank=0 tok_out=0 tok_in=0 kv_util=0.000 kv_hit=0.000 draft_accept=0.000 queue=0 engram_hit=0.000 engram_used=0.000 reqs_stock=0 reqs_steered=0 inflight=0.00 window_s=10.008
```

Three concurrent 400-token requests, each a few seconds long:

```
src=engine event=stats t=12 rank=0 tok_out=800 tok_in=36 kv_util=0.000 kv_hit=0.000 draft_accept=0.997 queue=0 engram_hit=0.734 engram_used=0.000 reqs_stock=2 reqs_steered=0 inflight=0.78 window_s=12.305
src=engine event=stats t=10 rank=0 tok_out=400 tok_in=18 kv_util=0.000 kv_hit=0.000 draft_accept=0.991 queue=0 engram_hit=1.000 engram_used=0.000 reqs_stock=1 reqs_steered=0 inflight=0.01 window_s=10.089
```

`inflight=0.78` is 9.6 request-seconds over the 12.3 s window — the three
requests' own overlap, with two finished and one still decoding at the tick,
so it is neither the peak of 3 nor the served total of 2. The next tick's
`0.01` is the partial interval after the last request finished.

## External stack: spark-ds41f (survey, 2026-11-08)

The stack inspected above is a fully engineered **vLLM** stack for the identical checkpoint and
revision (`DeepSeek-V4.1-Flash-1017`, `1bae0e10`) on the same GB10/sm_121 hardware, TP4 ring: ~47
engine, 6 TileLang, 15 b12x and 7 NCCL patches, image never published — knowledge, not code. Its
release table's 78.3 output tok/s at one stream, 198.4 at c8 and 5,549 tok/s prefill at 1M come from
their client and prompt shape, not ours, and our `tg t/s` is llama-benchy's **aggregate across
streams** (`benchmarking/README.md` rules 1–2; ladder C1/C2/C5/C10 = 67.18 / 89.9 / 113.4 / 115.4,
depth 0), so those figures are not comparable to that ladder without a same-window cell. The ~2× c8
appearance is a cell-and-units trap, not a measured gap: our nearest same-cell aggregate is the
shipped line's depth-0 **C8 159.61 ± 8.71** (S3 control), which their 198.4 exceeds by ~24 %; the
named falsifier is one same-window arm with their client shape against our line. Leads: the glibc
malloc pin is adopted as `zz-ds4-1017-malloc-pin-sglang.yaml`, A/B control the shipped canary and its
own receipts; the TileLang block-scaled-MMA patch says exact MXFP4 is reachable on sm_121a (LIKELY,
above); the attention-compute pin is answered above. Verify an env-carried knob with
`sparkrun export recipe <recipe>`: `sparkrun run … -n` renders only the serve command, so its
byte-identity to the canary is the **argv** half of the A/B and never the env half. A `command:`-line
flag can also be dropped unread by the launcher's `parse_known_args` (`launcher.py:907`) while the env
route reaches `boot.py`, so "the dry run looked identical" proves nothing about an env knob.
**Do not** copy their `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` — our launcher sets `False`
deliberately (`launcher.py:332-334`): expandable segments produced NaN logits above 64 prefill query
tokens on V4.1.

**Update 2026-11-20: the stack now serves a second, steered name, and this survey predates it.** Two
releases after the survey above, `spark-ds41f-1030` and `1107` serve one checkpoint under two names —
stock, and a GLP-steered one addressed per request — with the weights untouched (forum posts
[#122](https://forums.developer.nvidia.com/t/384438/122) and
[#124](https://forums.developer.nvidia.com/t/384438/124), 2026-10-30). Steering landed as `0258`
("off unless `WEIGHTLESS_STEER_PATH` is set", #401), the per-request selector as `0541-0542`, and
Spec v3 (`hc_fold_pre_engram`) vectors as `0805` via PR #738 while the shipped GLP-39 file keeps
steering as Spec v1 (`experiments/2026-10-26-spark-ds41f-candidate/candidate-55/README.md:25`). That
changes none of the survey's conclusions — same patches-plus-kernels image, still unpublished, still
not a fit lever — but it does mean the stack's config carries a second distribution entry (an 803 KB
GGUF in a gated MIT repository) and two `--served-model-name` flags whose order matters. Our probe for
it is [`zz-deepseek-v4.1-flash-1017-weightless-tp4-1m`](#zz-deepseek-v41-flash-1017-weightless-tp4-1m-authored-2026-11-20-never-booted),
authored and never booted: the image blocker above is the first gate, not the steering.

### The boot log, mined (2026-11-10): config, memory, and what the "2× prefill" claim rests on

A friend's 224-line serve log for this stack was supplied 2026-11-10 (untracked;
`head:~/benchmarks/fit-ds4-frac75-20261110/friend-spark-ds41f.log`) and read against the repo's own
release config (`releases/spark-ds41f-1107/cluster.json`, `docs/current-state.md`, `docker/README.md`
at `main` `798baf21`). It is a **boot log only**: `grep -ciE 'tokens/s|t/s|throughput'` = **0**, so it
carries no prefill measurement at all.

- **Boot identity.** vLLM `0.29.1rc1.dev187+gaf1c01499` on the canonical ARM64 nightly
  `docker.io/vllm/vllm-openai:nightly-af1c01499…` (digest `sha256:3cf14c52…`), vLLM tree
  `local-inference-lab/vllm` `19f2c20e…` (`integration/karmic-kraken-beta`), NCCL 2.30.7, image tag
  `spark-ds41f:1107` — a **local tag**: `docs/current-state.md:267` gives its built image id
  `sha256:3f32a962ce04`, and `docker/README.md` shows `bin/spark build image --apply`, no registry
  push. The log's served body is **not** the repo baseline 1017@`1bae0e10`: it is
  `dealignai/…-UNCENSORED-FP8` snapshot `c19ca5ca`, 48 shards (draft load selected 3/48), payload
  75.45 GB/rank.
- **Serve argv, as the engine printed it** (`non-default args`, log line 53): `load_format='direct'`,
  `attention_backend='TILELANG'`, `moe_backend='tilelang'`, `gpu_memory_utilization=0.82` **and**
  `kv_cache_memory_bytes=11274289152` (10.5 GiB), `max_model_len=1048576`, `max_num_seqs=16`,
  `max_num_batched_tokens=16384`, `long_prefill_token_threshold=16288`, `enable_chunked_prefill`,
  `async_scheduling`, `prefill_yield='short'`, prefix caching with 8192-token retention, dspark
  k=5 at `draft_tensor_parallel_size=4` with adaptive verification (row cost 0.035), CUDA graphs
  `FULL_AND_PIECEWISE` to 96 rows, **no `kv-cache-dtype` flag and no `--enforce-eager`**. The engine's
  own line proves the KV knob's precedence: "Initial free memory 113.16 GiB, reserved 10.5 GiB memory
  for KV Cache as specified by kv_cache_memory_bytes config and **skipped memory profiling. This does
  not respect the gpu_memory_utilization config**".
- **Memory, as the engine printed it.** `Model loading took 70.56 GiB memory and 44.4 s`;
  `[memory_breakdown] weights=70.56 GiB kv_cache=10.5 GiB workspace=1.54 GiB other_torch=1.88 GiB
  cudagraph=1.93 GiB non_torch_cuda=13.57 GiB free_memory=22.82 GiB`; `GPU KV cache size: 11,547,894
  tokens` (→ **976 B/token**, their packed layout, against our SGLang's 1670.75 B/full token);
  `API ready at +134.2 s`.
- **Their fit discipline.** Explicit KV cap instead of profiling; `--memory=112g --memory-swap=112g`
  on the container; host guards 5 GiB at 0.25 s pre-launch and 3 GiB at 2 s steady, each killing on
  the first sample below; `--load-format direct` loads 75.45 GB of payload in 30.88 s (2.44 GB/s) with
  "0.00 GB BF16 expanded in the ring, 0.00 GB converted in the GPU scratch, 0.00 GB copied by Torch",
  plus a 12-bit packed BF16 LM head.
- **The 8,000 t/s claim is not in either artefact.** The log carries **no throughput line at all**
  (`grep -ciE 'tokens/s|t/s|throughput'` = **0**); the repo's own TP4 four-node prefill rows are
  **6,030 / 5,985 / 5,680 / 5,173 tok/s at 32K / 131K / 256K / 512K** (`README.md` table, r6x vs
  `-1022`), and its three-node 1M run measured 4,460 / 4,384 at 32K / 131K. Our 1M cold-prefill mean
  is 4,090 tok/s at ~999k prompt tokens. The served body is also **not our checkpoint**: a
  `dealignai/…-UNCENSORED-FP8` derivative at 70.56 GiB/rank in memory, against our ds4 line's
  **76.89 GB/rank** MXFP4 mem usage (the 110.71 GiB/rank figure belongs to the Kimi arm, not ds4),
  with TileLang attention/MoE and an explicit KV-bytes budget. So "8,000 t/s" is backed by neither
  the log nor the repo, and it is neither a fit lever for the blocked rows (below) nor a comparable
  prefill number: a speed claim would need a same-length (32K **and** 1M) cell on the same
  checkpoint, which neither side has published. Do not quote 8,000 t/s.
- **The one transferable idea is already ours.** An explicit KV-bytes budget instead of a
  utilisation fraction — their `kv_cache_memory_bytes` skipping memory profiling — is the same
  mechanism as our `MAX_TOTAL_TOKENS` pin / `MEM_FRACTION_STATIC` pair, and it is the knob this
  lane's measured boot pulls. Nothing new to adopt; the rest of the stack is prefill speed (TileLang
  kernels, sequence-parallel prefill, L2 prefetch, async scheduling), not footprint.
- **Is it a fit lever for our rows?** Only in mechanisms we already have equivalents for. The explicit
  KV cap is the same direction as `max_total_tokens` / `MEM_FRACTION_STATIC` (the boot below tests
  it); `--load-format direct` removes the transient double materialisation (a host-spike and TTR
  lever, not a steady-state one — and our b12x_next loader is already in-place); the 12-bit LM-head
  pack and disk Engram save ~1 GiB-scale bytes, and our lane streams Engram from NVMe already. Their
  init ends at 22.82 GiB free on 113.16 GiB — **not** lower than our line's 34.92 GB post-load before
  the pool — so nothing here lowers our floor; the 6.3 GiB weight difference is their FP8-mixed
  quant against our MXFP4 body. The container `--memory=112g` cap is a blast-radius practice worth
  copying. The prefill-speed machinery (TileLang kernels, prefill sequence parallelism, L2 prefetch,
  async scheduling) is speed, not fit.
- **Reproducibility here.** Needs a ~40-patch vLLM fork built with `bin/spark build` on an idle host
  (no published image; our four ranks hold none), ~40 GB image and hours of build, license Apache-2.0
  for the repo (the checkpoint carries its own). A one-command boot is not available until that build
  exists; the build host would be `.30`/`.35` when not booting. This is **not** a lever for the
  blocked SM121 rows and must not be adopted as one.

## Upgrade candidates (measured elsewhere, not queued)

A 2026-10-19 search of upstream SGLang / FlashInfer / DeepGEMM / DeepEP work, DeepSeek-V4.1 PRs, and
published GB10 numbers produced a ranked shortlist, now consolidated in
[`DEEPSEEK.md`](DEEPSEEK.md) §10 — mechanism, expected effect, the
exact flag or artifact, a dated primary source, and a pre-registered interleaved A/B per candidate.
None of it is measured on this lane, and none of it is a recipe change:

- **Measured and adopted 2026-10-21** — (4) the TensorFold v0.6 engine bump: c8 **+26.5 %**, c16
  **+25.7 %** (worst treatment boot beats the best control boot at both), cold prefill **+24.6 %**
  at 32k and **+39.5 %** at 131k, c1 flat, c4 +10.9 % with overlapping ranges; six interleaved
  boots — `~/benchmarks/ds4-v06-ab-20261021/REPORT.md`. The shipped pin now is the v0.6 image
  (`d6e4c10d…`, engine 0.6.6 at commit `3825f62`). (6) `reasoning_effort: high` instead of max:
  paired same-task A/B, **10.6 %** fewer reasoning tokens with house 37/37 on both arms and no
  pass→fail flip — but the bar is cleared by 0.6 points and one task (`hard-rev`, 128 → 43) carries
  most of it; treat it as "just clears", not a headline. (P0) the GPU clock-latch audit is closed
  negative (2026-10-19).
- **TP=4-only, upgrade candidates for `.30`–`.33`** (frozen by the 2026-10-18 owner policy) —
  `--min-free-slots-delay 1` (+21 % C8 decode on 4xGB10), prefix-cache truth via
  `--enable-cache-report` / `lpm`, candidate-only indexer scoring (upstream #43401), TRT-LLM sparse
  MLA (`--dsv4-attn-backend trtllm`, 2.26x kernel geomean on GB10), a newer SGLang tree on CUDA 13.3,
  encoder SWA bounded replay, DSpark compact verify (#42718), and a 1017 NVFP4 W4A4 checkpoint.
  DCP2 is blocked upstream (the DCP x DSpark allowlist is Kimi Linear only).
- **Checked and rejected** — the SM100-only low-latency chain, mHC split-K, the verify-cap sweep,
  L2 sub-gates, the FP4-indexer flag, locked clocks, 1,024-token chunks,
  `--num-continuous-decode-steps`, HiCache/offload and EP>1; reasons per row in the note.
  The EP=4 arm was re-tested 2026-10-22 with the decode and prefill CUDA graphs disabled and
  still hit the same guard at MoE prepare (`dsv41-moe-E96-N2304-k6-M5 failed to prepare …
  planned dynamic direct routing is unsupported for this launch shape`) — so the rejection is
  route-plan geometry, not graph capture. Trial log on the head:
  `~/benchmarks/knapcio-tp4-20261022/ep4-eager-serve.log`.

The shortlist's A/B rules are this lane's own (§12.16): alternate arms A/B/A/B, `--fresh` on every
bench call, assert `/v1/models` per boot, pre-register the target cell and falsifier, three boots per
arm for anything quoted, and hold the shipped pool/pin constant across arms.

## Declined updates

### Update finding `3e3f6fa5e789` — `patrickbdevaney/DeepSeek-V4.1-Flash-1214-128GB-384E-IQ1M-GGUF` (declined 2026-12-20)

The `D:newer-quantisation` finding proposes replacing the top-level `model:` of
`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` with
`patrickbdevaney/DeepSeek-V4.1-Flash-1214-128GB-384E-IQ1M-GGUF` (observed
HF API sha `aba09e51233d7c586780865728ec265923fe2fd0`, lastModified
2026-12-19T20:55:29Z, MIT). It is **not adopted** — it is a 7-shard IQ1_M
llama.cpp pack for a custom tiered-expert fork, not a newer quantization the
lane can serve:

- **runtime mismatch** — the repo carries `DeepSeek-V4.1-Flash-1214-128GB-384E-A384g-IQ1_M-00001..00007-of-00007.gguf`
  plus `dspark-...Q8_0.gguf` and `mmproj-...bf16.gguf` for
  `patrickbdevaney/llama.cpp` branch `v41-384-tiered` @ `40b326ae2c89`, with
  tiered experts aimed at Jetson Thor. The lane arm is a `flare-glp` TP=4
  runtime with no image or arm for that fork, so the pack cannot be served here.
- **not a newer base quant** — the pack is derived from the same base revision
  already pinned; the recipe's top-level model/revision
  (`deepseek-ai/DeepSeek-V4.1-Flash-1214` @ `1589ebaad349c28fa53ee02584ff0b48c1728522`)
  is only the runtime-cache leaf and served metadata, while the serving weights
  come from `flare_glp.source`
  (`littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless` @ `9a52ea6d839b2d5182b70f145ab680cea111c82b`).
- **receipt and contract** — swapping the top-level model would break the
  runtime-cache-leaf/published-source contract and orphan the 2026-12-19
  measured receipt.

`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` is
unchanged. An archival tombstone at
[`attic/ds4/zz-declined-patrickbdevaney-deepseek-v4.1-flash-1214-128gb-384e-iq1m-gguf.yaml`](../../attic/ds4/zz-declined-patrickbdevaney-deepseek-v4.1-flash-1214-128gb-384e-iq1m-gguf.yaml)
records the declined repo and finding identity so the update census skips the
repo; it is not a runnable arm and must not be booted.

## Quality benchmarks

`recipes/ds4/benchmarks/` holds the quality comparison of the two live cluster
gateway aliases (`deepseek` = official weights, `deepseek-turbo` = EXL3 2.9 bpw) —
a harness, not a recipe. Headline: **parity within noise** (house 36/37 both,
hard tier 17/18 both, same single failure). Method and caveats in
[`benchmarks/README.md`](benchmarks/README.md); published reference scores for the
unquantized model in [`benchmarks/REFERENCE-SCORES.md`](benchmarks/REFERENCE-SCORES.md).

## Declined updates

### Update finding `acca7b367868` — `cglab-org/DeepSeek-V4.1-Flash-1214-REAP192-7dom-EXL3-3.28bpw` (declined 2026-12-20)

The `D:newer-quantisation` finding proposes repinning
`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` from
`deepseek-ai/DeepSeek-V4.1-Flash-1214` to
`cglab-org/DeepSeek-V4.1-Flash-1214-REAP192-7dom-EXL3-3.28bpw`. It is **not adopted**:

| item | evidence |
|---|---|
| checkpoint identity | the candidate is an experimental, under-evaluation REAP K=192 derivative (384 → 192 routed experts per layer, vision dropped, 7-domain calibrated) in EXL3 3.28 bpw format, and it additionally requires source FP8 Engram shards. It is not a drop-in newer quantisation of the pinned weights. |
| runtime support | the target recipe is not an EXL3 arm: it serves the pinned `littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless` TP=4 core from `flare_glp.source` plus the `msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40` steering vector through `flare-glp`, and its top-level `model`/`model_revision` are runtime-cache and served-metadata selectors rather than the served weights. There is no live in-tree ds4 EXL3 loader lane (the retired EXL3/vLLM material is under `attic/ds4/`). |
| `flare-glp` compatibility | swapping in the candidate would break the published FLARE core, the GLP vector pairing, the trust files, the dual-name served aliases (`deepseek-ai/DeepSeek-V4.1-Flash-1214` and `deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless`), and existing receipts. The candidate has no `flare-glp` loader or compatible steering pairing. |
| revision pin | the finding carries no resolved 40-character `model_revision`, so none is pinned. |

`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` is unchanged:
`model: deepseek-ai/DeepSeek-V4.1-Flash-1214`,
`model_revision: 1589ebaad349c28fa53ee02584ff0b48c1728522`, `flare_glp.source`, the GLP pin,
and the container digest stay exactly as they are. An archival tombstone at
[`attic/ds4/zz-declined-cglab-org-deepseek-v4.1-flash-1214-reap192-7dom-exl3-3.28bpw.yaml`](../../attic/ds4/zz-declined-cglab-org-deepseek-v4.1-flash-1214-reap192-7dom-exl3-3.28bpw.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not
be booted.

### Update finding `6ce2d300d21f` — `cglab-org/DeepSeek-V4.1-Flash-1214-REAP128-Coding-EXL3-3.28bpw` (declined 2026-12-20)

Update finding `6ce2d300d21f` proposed replacing this arm's model with
`cglab-org/DeepSeek-V4.1-Flash-1214-REAP128-Coding-EXL3-3.28bpw` (Hugging Face
sha `65aaf69632135863bac573049e0032d9f227cdb4`, `quant_method` `exl3`). That
repository is a REAP128-pruned EXL3 derivative, not a drop-in newer quantisation
of `deepseek-ai/DeepSeek-V4.1-Flash-1214`. This lane serves the pre-exported,
signed `littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless` core with the
`msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40` steering vector through
the `flare-glp` runtime, which has no EXL3 loader, and the GLP vector does not
apply to a pruned EXL3 checkpoint.

The top-level `model:`/`model_revision:` identity is also intentionally frozen
because it keys the runtime-cache leaf (see above), so changing it would orphan
local trust files and plugin state. The finding is declined and suppressed in
`tools/recipe-updates-accepted.json`, with an attic tombstone at
`attic/ds4/zz-declined-cglab-org-deepseek-v4.1-flash-1214-reap128-coding-exl3-3.28bpw.yaml`.
`recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` is
unchanged.

## Attic index

Everything under `attic/ds4/` — the retired EXL3/vLLM lane, the SM121 survey and picom probe
arms, and all lane history. Nothing here is a shipped recipe; some of it is still read by frozen
regression guards in `tests/` (via `ATTIC_DIR`), which is deliberate. Restore a file with
`git mv attic/ds4/<file> recipes/ds4/<file>`.

| File | What it holds / the question it answers |
|:--|:--|
| `README.md` | The attic's own index: why the EXL3/vLLM material was archived, the retired recipes, each doc's role, and how to restore a file. |
| `AGENTS.md` | Three documents, appended newest-last: the former ds4-family agent guide (EXL3/vLLM era — model anatomy, the 203 GB Engram residency wall, the DSpark k-sweep, §1–§14); the live-lane guide for the knapcio + TensorFold lanes (§1–§14); and the pre-rewrite `recipes/ds4/README.md`. All §N numbering preserved so existing `§N` citations still resolve. |
| `NOTES.md` | Appended 2026-10-14 from `recipes/ds4/NOTES.md`: the combined local HF repo (EXL3 + Engram + prompt) build/boot record and the Engram-from-HF builder notes for the TP=2 lane. |
| `ds4_NOTES.md` | The session working record for the retired EXL3/vLLM lane. |
| `DSPARK-TP3-STUDY.md` | Feasibility study for DSpark speculative decoding at TP=3/TP=6, where the drafter's head and expert counts do not divide the TP degree. Verdict: feasible; implemented and booted 2026-09-27. |
| `MEMORY-RECLAIM-PLAN.md` | Host-memory reclaim analysis for the EXL3 lane: the `instanttensor` load path is closed (incompatible with this checkpoint) and cache drops are not a mitigation. |
| `PERF-ISSUES.md` | Long-context performance triage of the EXL3 1M arms: the observed collapse is the cost of a cold deep prefill, not decode starvation. |
| `zz-declined-cglab-org-deepseek-v4.1-flash-1214-reap192-7dom-exl3-3.28bpw.yaml` | Declined-update tombstone (never booted) for finding `acca7b367868`: `cglab-org/DeepSeek-V4.1-Flash-1214-REAP192-7dom-EXL3-3.28bpw` was not adopted against the `flare-glp` arm; keep the live recipe unchanged. |
| `zz-declined-cglab-org-deepseek-v4.1-flash-1214-reap128-coding-exl3-3.28bpw.yaml` | Declined-update tombstone (never booted) for finding `6ce2d300d21f`: `cglab-org/DeepSeek-V4.1-Flash-1214-REAP128-Coding-EXL3-3.28bpw` was not adopted against the `flare-glp` arm; keep the live recipe unchanged. |
| `zz-ds4-1017-main-tree-sglang.yaml` | Retired 2026-11-03 — the S0 control arm: stock main-tree SGLang `6563312`, no adapter overlay, flag-level survey vehicle. Measured NEGATIVE on the two runners tried (cutlass ÷128 geometry, triton OOM; `marlin` untried there): the 1017 did not boot in that image without the vendored padding. Its `container:` is a fleet-local tag, never published — why the file moved instead of gaining a registry pin (the publish command is in `AGENTS.md`). |
| `zz-deepseek-v4.1-flash-1017-picom-tp4-1m.yaml` | Retired 2026-11-18 — the picom probe arm: booted and smoke-verified 2026-11-17 (`head:~/benchmarks/picom-20261117/`), and its configuration is what the shipped picom arm carries. The contract guards now read the shipped exact arm. |
| `deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml` | Retired 2026-12-22 under batch `retire-ab26df936e1d` — the lossy `PICOM_OEA=4,12,9` twin of the shipped picom arm; provenance in `ARMS-MANIFEST.md`. |
| `zz-ds4-1017-picom-memory-growth.yaml` | Retired 2026-12-22 — the Picom family #27 memory-growth probe. Measured on 2026-12-07 (receipt `rcpt-3e3752581fbd`, measured=1, healthy, oom clean): peak growth **0.243 GiB** on node-31 (plateau 0.209 GiB), 0.000 GiB on nodes 32–34; cap not reached, admitted 1.286 GiB of the 4.0 GiB budget. Provenance in `ARMS-MANIFEST.md`. |
| `zz-deepseek-v4.1-flash-exl3-tp4-1m-tensorfold-sglang.yaml` | Retired 2026-11-18 — EXL3 TensorFold TP=4 topology arm: **refused at argument validation** 2026-10-24 (task `0e1ba22adca89044_62e26734c214`, `--tp 4: DeepSeek-V4.1-Flash runs on one or two GPUs on CUDA`), so the TP=2-vs-TP=4 number cannot exist on that stack. A measured negative, not a boot. |
| `zz-ds4-1017-08c8657f-template-ab.yaml` | Retired 2026-11-18 — chat-template A/B treatment half: booted in `head:~/benchmarks/fit-ds4-template-ab-20261110/` and `fit-ds4-rev08c8657f-validate-20261110/` (cells with exits and JSON). |
| `zz-ds4-1017-malloc-pin-sglang.yaml` | Retired 2026-11-18 — glibc malloc-pin A/B treatment: booted 2026-11-10, `head:~/benchmarks/tp4-20261110b/malloc-ab32-treatment/` (ladder JSON, task id, launch log) against `malloc-ab32-control/`. |
| `zz-ds4-1017-picom-engram-batch8.yaml` | Retired 2026-11-18 — Engram read batch 8: booted phase 4 (`head:~/benchmarks/picom-prod-20261118/phase4/`); FLAT, not adopted. |
| `zz-ds4-1017-picom-out256k.yaml` | Retired 2026-11-18 — 262,144-token reply ceiling: booted phases 1–2 (`…/picom-prod-20261118/phase{1,2}/`); adopted into the production pair. |
| `zz-ds4-1017-picom-prefill16k.yaml` | Retired 2026-11-18 — 16384-row prefill chunks: booted phase 3 (`…/phase3/`); PASS, adopted into the production pair. |
| `zz-deepseek-v4.1-flash-1017-fp4kv-tp4-1m-sglang.yaml` | Retired 2026-12-15 under the 20 TB pool cap (frozen ranked list `retire-949b4908.json`, ranked #7: score 53.7, verdict failed) — the FP4-KV TP=4 1M probe with the symbol-retarget and overlay launcher mods. |
| `zz-ds4-1017-sm121-arm3-control-marlin-dummy.yaml` | Retired 2026-11-18 — `load_format: dummy` loader probe: booted 2026-11-10, `head:~/benchmarks/tp4-20261110b/marlin-dummy-{078,085}/`. |
| `zz-ds4-1017-sm121-arm3-control-marlin-serial.yaml` | Retired 2026-11-18 — single-thread loader variant: **attempted and refused** 2026-11-09/10, both boots died 4–6 s after `Load weight begin` (`head:~/benchmarks/tp4-20261110b/marlin-streamer-085{,b}/`). |
| `zz-ds4-1017-sm121-arm3-control-marlin.yaml` | Retired 2026-11-18 — marlin MoE backend variant: boot attempt 7 (task `1c0dffa45afa6e47_ea9d4f8276e4`), and the canonical `/tmp/sparkrun_serve.log` capture limitation was measured on it. |
| `zz-ds4-1017-sm121-arm3-control.yaml` | Retired 2026-11-18 — the arm-3 serve line and arm 5's paired control: several boots 2026-11-09 (`head:~/benchmarks/sm121-arm3-control-20261109/`, `sm121-arm5-20261109/`). |
| `zz-ds4-1017-sm121-arm5-fi073.yaml` | Retired 2026-11-18 — FlashInfer 0.7.3 sparse-MLA port: boots 1–7 on 2026-11-11 (`head:~/benchmarks/arm5-fi073c-20261111/`). |
| `zz-ds4-1017-sm121-arm5-trtllm-mla.yaml` | Retired 2026-11-18 — TRT-LLM sparse MLA: **attempted and refused** 2026-11-10 by the in-image arch gate (`backend='trtllm-gen' requires SM100/SM103, got SM121`, task `1c0dffa45afa6e47_e3ca507fd4c2`). |
| `zz-ds4-1017-sm121-indexer-scoring.yaml` | Retired 2026-11-18 — indexer-scoring arm 3: booted 2026-11-09/10 (task `1c0dffa45afa6e47_41b2d1c0cb36`, `head:~/benchmarks/sm121-arm3-control-20261109/`). |
| `deepseek-v4.1-flash-exl3-tp3-vllm.yaml` | Retired EXL3/vLLM recipe — TP=3, 300K context (3 nodes). |
| `deepseek-v4.1-flash-exl3-tp4-vllm.yaml` | Retired EXL3/vLLM recipe — TP=4, 300K context (4 nodes). |
| `deepseek-v4.1-flash-exl3-tp4-1m-vllm.yaml` | Retired EXL3/vLLM recipe — TP=4, 1M context (4 nodes). |
| `deepseek-v4.1-flash-exl3-tp6-vllm.yaml` | Retired EXL3/vLLM recipe — TP=6, 300K context (6 nodes). |
| `deepseek-v4.1-flash-exl3-tp6-1m-vllm.yaml` | Retired EXL3/vLLM recipe — TP=6, 1M context (6 nodes). |
| `mods/` | The mods the retired recipes mounted, plus one provenance copy. `mount-dsv41-exl3-patches` installs tonyd2wild's DeepSeek-V4.1-Flash vLLM patch set (incl. the Engram-on-disk reader and the TP=3/6 draft virtual-heads config fix); `bound-engram-cache` is an opt-in post-patch mod that `fadvise(DONTNEED)`s the Engram reader's read-once pages out of the host page cache; `dsv41-vision-overlay` is the archived TP=2 vision trial, SHIPPED 2026-10-15 into `mods/tensorfold-dsv41-launcher` (see the vision knob above). |
| `tuning/` | The vLLM autotuning cache for the EXL3 3.5 bpw (`bot-lab-21/…-Pollard`) checkpoint at TP=6 — MoE and FP8 kernel configs plus the tuning report. |


---

## Footnotes from root README

_These footnotes were moved here from the root [README.md](../../README.md) to keep the main index concise. They document arm-specific measurement provenance._

* _The **tensorfold** row's C2/C5/C10 are the **0.6.3 engine's** 2026-10-18 5-run ladder (`ds4-1017-ab-interleaved-20261018`). The shipped image was bumped to the v0.6 engine on 2026-10-21; on the depth-0 profile (c1/c4/c8/c16, 3 runs/cell, 3 boots per arm) it reads **64.5 / 51.2 / 52.5 / 53.2** t/s against the 0.6.3 control's 64.7 / 46.1 / 41.5 / 42.3 — c8 **+26.5 %**, c16 **+25.7 %** with the treatment's worst boot above the control's best, c1 flat, c4 +10.9 % with overlapping ranges — and cold prefill **2,077** t/s @ 32k / **2,073** @ 131k (+24.6 % / +39.5 %). `~/benchmarks/ds4-v06-ab-20261021/REPORT.md`; lane [`recipes/ds4/README.md`](recipes/ds4/README.md#deepseek-v41-flash-tensorfold-tp2-1m-sglang)._
* _The **picom -oea** row (retired to `attic/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml` on 2026-12-22, batch `retire-ab26df936e1d`) is the same recipe plus `PICOM_OEA=4,12,9`, a batch-aware, **lossy** MoE re-route, measured one boot per side (`phase6/ladder.csv`): **+5.4 % at C5 and +4.0 % at C10**, C1 +4.5 % inside the spreads — one boot per side, not a repeated measurement. Accuracy on the same single battery: **13/13, 12/13, 12/13** at **108.1 / 136.7 / 131.8 s** total, runs 2–3 missing `shell-repro-rounding` (`head:~/benchmarks/picom-prod-20261118/final-20261118/bootB-oea/`), which sits inside the exact arm's own **110.2–133.4 s** range (medians 131.8 against 125.1, inside either arm's 21–24 % run-to-run spread), so the shortcut's only measured advantage is the concurrency ladder; both arms lead the SGLang line's **147.1–152.9 s** on that battery, this one by **13.8 %** at the median, ranges disjoint in the sample — LIKELY, one boot per arm against a ~7 % inter-boot floor — with `stub-service-client` at 11.4 / 11.0 / 10.8 s, house **37/37** and the same needle results as the exact boot. **No accuracy loss was found on the house or needle cells; that is not a guarantee beyond them.**_
* _The shipped picom arm above supersedes `zz-deepseek-v4.1-flash-1017-picom-tp4-1m`; the retired lossy twin and the `zz-ds4-1017-picom-*` arms (now `attic/ds4/`) stay the experiment record that selected this configuration. Design, the two integrated upstream PRs and every open boot gate: [`recipes/ds4/README.md`](recipes/ds4/README.md) — `sparkrun run … -o env.PICOM_RANK_TAILS=30,31,32,33`._

Re-measured 2026-12-10 on the `ds41f-22a39ac` container rebuild (`ghcr.io/littlecedar/littlecedar-picom:ds41f-22a39ac`, digest `sha256:eebd3c49…`): healthy 4-node boot, OOM clean, TTR 43.4 s; ladder (d0 / pp 2048 / tg 128, n=5) C1 76.56 mean (median 81.79) / C2 94.83 / C5 111.83 / C10 125.26 t/s, within this lane's documented 7–25 % inter-boot floor of the shipped row (the C1 mean is depressed by the cold first sample), so no new throughput claim. Quality on the same serve: contract 2/2, bfcl 2/2, hard 2/2, needle 2/2 (2048 and 8192), house 2/4 on the 4-case battery. This is the shipped picom arm rebuilt, not a rival: the row and its numbers stay as shipped, and this receipt plus digest is the container-build provenance (the PR #38 interleave behavior was not exercised here).
