# Liquid AI lane

Liquid AI's LFM3 family and its `d1-*` system-one siblings: small (1.7B–2.2B) edge models with a
**hybrid `conv` + `sliding_attention` + `full_attention`** stack, shipped as `transformers`
custom-code architectures (`auto_map` → `trust_remote_code` required) with vendor GGUF mirrors
carrying LEAP quantization metadata.

**One arm ships, booted and measured 2026-11-07.** `LFM3-1.7B` runs on llama.cpp from the
vendor's Q4_K_M GGUF (§Arms, §Measurement): c1 143.27 tg t/s after the 2026-12-13 digest
repin (137.51 at the original 2026-11-07 boot), house 93, and the boot was the
engine-support test that mattered — the pinned image loads `lfm3`. A bf16 vLLM arm was authored
and retired the same day, because the pinned vLLM predates the architecture (§Engine routes).
The remaining collection members are frozen register rows in `mad-science/queue.json` (the live record is autofactory).

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Roster — the `LiquidAI/lfm3` collection, read 2026-11-02

| repo | params | `model_type` | task | GGUF mirror |
|---|---|---|---|---|
|`LiquidAI/LFM3-1.7B-Base`|1728.8M|`lfm3`|text-generation|— (fine-tune target)|
|`LiquidAI/LFM3-1.7B`|1728.8M|`lfm3`|text-generation|`LFM3-1.7B-GGUF` — Q4_K_M 1.1 GB … BF16 3.5 GB|
|`LiquidAI/LFM3-VL-2B`|1918.2M|`lfm3_vl`|image-text-to-text|`LFM3-VL-2B-GGUF`|
|`LiquidAI/LFM3-Audio-2B`|2002.3M|`lfm3_audio`|any-to-any (ASR + TTS)|`LFM3-Audio-2B-GGUF`|
|`LiquidAI/LFM3-Omni-2B`|2166.9M|`lfm3_omni`|any-to-any (vision + audio)|`LFM3-Omni-2B-GGUF`|
|`LiquidAI/d1-Omni-2B`|2166.9M|`lfm3_omni`|audio-text-to-text, `AutoModel` — system-one decision|`d1-Omni-2B-GGUF`|
|`LiquidAI/d1-2B`|1918.2M|`lfm3_vl`|image-text-to-text, `AutoModel` — system-one decision|`d1-2B-GGUF`|

`d1-*` are **not chat models**: they are `AutoModel` system-one scorers (tags `decision`,
`calibration`, `feature-extraction`) fine-tuned from `LFM3-VL-2B` / `LFM3-Omni-2B`. They live in
this lane with the rest of the family, but the decision lane's instrument measures them — the
prefill-only ladder (`tools/decision-ladder.py`), never `llama-benchy`, which will find no chat
completion to drive.

## Architecture, from `LFM3-1.7B/config.json` (read 2026-11-02)

24 layers, hidden 2048, 16 heads / 4 KV heads, `head_dim` 128, vocab 128,000, 262,144-token
context, `tie_word_embeddings`, sandwich norm, `transformers_version` 5.12.1. The stack is
**hybrid, not transformer-uniform**: `conv` layers with a 7-slot cache, `sliding_attention` at
window 256, and `full_attention` — the shipped pattern is `conv, conv, full, conv, sliding, …`,
i.e. 13 conv + 6 full + 5 sliding. Consequences an operator will otherwise trip on:

- **`trust_remote_code` is mandatory.** The repo ships `configuration_lfm3.py` / `modeling_lfm3.py`
  via `auto_map`; a server that refuses remote code cannot load the arm at all.
- **KV cache is not the whole cache.** Conv state is per-layer and fixed-size, so the usual
  `mem-fraction-static` × context heuristic over-estimates reserve and under-estimates the
  non-KV state. Measure the resident footprint; do not compute it from the text config.
- **Custom architecture means engine support is a boot gate, not an assumption.** A `lfm3*`
  `model_type` must exist in the shipping engine: llama.cpp support is *evidenced* by the vendor
  publishing GGUFs (LIKELY, not verified for the fleet's resident image commit), and vLLM/SGLang
  support for `lfm3` is **unverified** — LFM2 was upstream in vLLM, LFM3 has not been checked here.

## License posture — `license: other`, LFM Open License v1.0

All seven repos carry `license: other`; the GGUF mirror's `LICENSE` file is **LFM Open License
v1.0**, Liquid AI's own terms with the usual use/control definitions. That is a license class this
registry had not shipped, so per `AGENTS.md` ("a new license class goes to the register first") the
ship posture went to the owner rather than a lane — **ruling 2026-11-02: ship as ordinary arms**,
no eval-only banner, recorded as `mad-science/QUESTIONS.md` `#56` (settled, in
`mad-science/TODO.md` §"Settled questions"). A *published fine-tune* is still a redistribution under
Liquid's own terms, which is `finetuning/`'s business and not a recipe flag.

## Instruments — one per modality, and they are not interchangeable

A 1.7B text model, a VL shim, an ASR/TTS model and an omni model do not share a ladder. The lane
picks the instrument the deliverable needs: `benchmarking/concurrency-ladder.yaml`
(`llama-benchy`) and `benchmarking/standard-suite.yaml` for the **text** arms; the decision ladder
(`tools/decision-ladder.py`, `tools/jev-decision-bench.py`) for `d1-*`; and for `LFM3-Audio-2B` a
word error rate against known text — [`tools/audio-asr-tts-probe.py`](../../tools/audio-asr-tts-probe.py)
scores `/v1/audio/transcriptions` against the sentence the clip is known to speak, then speaks that
sentence back through `/tts` and scores the round trip. Reporting a `C1 t/s` from an audio model
would be a category error, not a measurement.

**Vision has no instrument yet, and that is a scope fact rather than a gap to paper over.**
`benchmarking/standard-suite.yaml` is tool-eval-bench's core 15 — text tool-calling, greedy, 8
turns — and carries no image or audio task; nothing else in this tree scores image understanding
(`tools/pooling-bench.py`'s `image_url` paths feed *embedding and rerank* arithmetic, not a VLM
answer, and `tools/synthetic_png.py` synthesises solid-colour fixtures for those). So
`liquidai-lfm3-vl-2b-arm` and `liquidai-lfm3-omni-2b-arm` can honestly produce throughput and
**acceptance** — the request took an image part and the reply was not blank — never an accuracy
number, and a queue row promising them a "standard suite" score overstates what exists. The media
lane's whistle chain is speech in, not vision. The speech member is the only one of the three with
a real quality cell, which is why `zz-liquidai-lfm3-audio-2b-llamacpp` remains `zz-` while the
Omni arm shipped on measured acceptance and WER cells.

## Arms — measured 2026-11-07

| recipe | engine / pin | weights | result |
|---|---|---|---|
|[`liquidai-lfm3-1.7b-q4km-llamacpp.yaml`](liquidai-lfm3-1.7b-q4km-llamacpp.yaml)|llama.cpp — the registry's own arm64/sm_121 build at upstream `b80ec40` (rebuilt 2026-12-08 on CUDA 13.5.0), `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261210@sha256:c6eddf71…`, built by `llamacpp-engine` run 48011070837|vendor Q4_K_M GGUF, 1,099,627,808 B|**loaded and served `lfm3`** (no unknown-arch), ladder and house below|

It ships as an **ordinary arm**, not eval-only: LFM Open License v1.0 (`license: other`) went to
the owner rather than a lane, and the 2026-11-02 ruling (`mad-science/QUESTIONS.md` `#56`) is ship
ordinary — §License posture above. It is booted and measured (§Measurement); the root index's
C1–C10 for the row stay `—` anyway, because this arm serves one slot and its `c > 1` cells time
queuing, not concurrency — a number there would not be the index's shape.

**The arm does not use the resident scitrera pin, and that is a finding, not a preference.**
`scitrera/dgx-spark-llama-cpp:b10549-cu131` carries llama.cpp `b2e5e9b` (2026-08-21), and `lfm3`
did not exist in llama.cpp until `19cce691` (2026-10-27, PR #31252 `model : add
LiquidAI/LFM3-1.7B and LiquidAI/LFM3-VL-2B`); the registry's own previous `upstream-a37cc46`
build is 2026-10-21, also short of it. The GGUF itself declares `general.architecture = lfm3`
(read from the pinned file's header), so either older image would die in model load with an
unknown architecture rather than test anything. The arm therefore pins the 2026-11-05 ref, which
also carries the later LFM3 work (#31598 spec-decode, #31608 NVFP4 GGUF, #31683 KV-shift fix), and
takes `executor_config: entrypoint: ""` because that image keeps `llama-server` as its
`ENTRYPOINT`.

The command was authored as the **honest test**: nothing is passed that a successful boot would
make true by assertion. It uses `--jinja` and no `--reasoning-format`, and no parser flag exists
anywhere in the arm — the GGUF embeds the current template (12,129 B, byte-identical to the repo's
`chat_template.jinja`). The boot answered the parser question in passing: the suite's 15 scenarios
came back with **0 failures**, so the Jinja path does drive `<tool_call><function=…>` tool calls
without a `--tool-call-parser` flag; whether a thinking trace is split into `reasoning_content`
versus left in content is still unrecorded (see below).

**Measurement (2026-11-07).** First boot, `.30`, through the campaign driver (180 s, rc=0). The
GGUF header reads `general.architecture = lfm3` with 24 blocks and 16 heads, and the then-pinned
`upstream-6023692` image — llama.cpp at `6023692`, the ref that carries `LLM_ARCH_LFM3` —
loaded and served it, so the engine-support question this arm existed to answer is **yes**. The
checkpoint is pinned `cd0c74c5` and was pre-staged on the node's shared cache as
`HuggingFace/LiquidAI/LFM3-1.7B-GGUF@cd0c74c5…` (Q4_K_M, 1,099,627,808 B; `refs/main` and trees
written), the image pulled by digest.

Ladder, `benchmarking/concurrency-ladder.yaml` (depth 0, pp 2048, tg 128, five runs):
| cell | pp t/s | tg t/s | ttfr |
|---|---:|---:|---:|
|c1|12762.8 ± 99.6|**137.51 ± 2.90**|143.9 ms|
|c2|3099.9 ± 71.8|127.56 ± 2.64|681.2 ms|
|c5|2123.6 ± 27.1|121.37 ± 1.03|2295.3 ms|
|c10|1921.7 ± 12.6|121.16 ± 1.27|4927.7 ms|

**Read the `c > 1` cells as queue time, not as concurrency.** The arm serves `parallel: 1`, so
every extra request waits for the single slot: the drop from 137.5 to 121 t/s while ttfr grows
0.14 s → 4.9 s is one slot serialising work, not a throughput ceiling. The ladder was taken with
`ARM_ALLOW_FEW_SLOTS=1` for that reason; a `parallel: 8` variant would be a different arm and a
different claim, and none of these cells belongs in the root index's concurrency columns.

House: **score 93** — 15 scenarios, 13 pass, 2 partial (`TC-11`, `TC-14`), 0 fail. The engine's
own timings agree with the instrument (serve log: prompt 1,831 tokens at 13,630 t/s; decode 128
tokens at 133.65 t/s). Receipt
`~/benchmarks/liquidai-20261107/receipts/liquidai-lfm3-1.7b-q4km-llamacpp.json`, window
`~/benchmarks/tp12-20261107/liquidai-lfm3-1.7b-q4km-llamacpp/`, campaign journal in the campaign
root.

**The family's decision members live in this lane too.** `d1-2B` ships as
[`liquidai-d1-2b-q8-systemone-llamacpp.yaml`](liquidai-d1-2b-q8-systemone-llamacpp.yaml) — a
prefill-only `/v1/systemone` scorer measured by `tools/decision-ladder.py`, never `llama-benchy`
(§[liquidai-d1-2b-q8-systemone-llamacpp](#liquidai-d1-2b-q8-systemone-llamacpp)). It is a `lfm3_vl`
fine-tune of `LFM3-VL-2B`, so it also needs the `lfm3vl` projector, which the same pinned llama.cpp
build carries; a d1 arm alone covers the endpoint and head-semantics question that `d1-Omni-2B`
then extends with audio (§[zz-liquidai-d1-omni-2b-q8-systemone-llamacpp](#zz-liquidai-d1-omni-2b-q8-systemone-llamacpp)).

**The fleet-smoke vehicle** is [`zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp.yaml`](zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp.yaml):
a cheap boot check for every `littlecedar-llamacpp` rebuild, not a lane arm. Its contract and
2026-12-13 digest re-resolution are recorded in §Fleet-smoke vehicle and the footnotes below.

**Engine routes (2026-11-07 survey).** llama.cpp is the only LFM3-capable *pinned* engine this
registry holds: the `upstream-b80ec40` image carries `LLM_ARCH_LFM3` and covers the whole
family — text, the `lfm3vl` projector, `lfm3a`/`lfm3a_gen` audio, and `d1` through
`/v1/systemone`. Three other routes are closed at their current pins: the pinned vLLM b12x image
(`cf5a2a53…`) is vLLM `0.1.dev21830+g8244d1c44` (2026-10-15) and its model registry carries only
`Lfm2`/`Lfm2Moe` — upstream vLLM added LFM3 text on 2026-11-06 (`c96e5f60bb`, PR #65826), after
that image, which is why the bf16 vLLM arm authored alongside this one was retired unshipped
rather than queued; SGLang v0.5.22 has no `Lfm` entry at all; and the resident scitrera llama.cpp
pin predates LFM3 (above). A vLLM or SGLang arm becomes viable only on a re-pin. Two instrument
gaps follow from the same survey: `benchmarking/standard-suite.yaml` is **text-only** — it has no
VL cells, so a VL queue row's "standard suite" wording overstates what exists today — and audio
arms need the media lane's `Cactus-Compute/whistle` WER chain (§Instruments).

**Instruments — the text lane's, and one boot.** Ladder:
`sparkrun benchmark performance <recipe> --profile benchmarking/concurrency-ladder.yaml`
(`llama-benchy`, c 1/2/5/10, depth 0, pp 2048, tg 128, five runs). Suite:
`benchmarking/standard-suite.yaml` (`tool-eval-bench` core 15, greedy, 8 turns). A tool-calling
cell of 0 on the first boot is a **parser** question before it is a model question: check the
serve log's template/tool lines, then add a parser flag only if the engine lists one for this
template. Receipts belong in `~/benchmarks/liquidai-<date>/`.

## Fleet-smoke vehicle — zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp

[`zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp.yaml`](zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp.yaml) is a
standing cheap boot check for every `littlecedar-llamacpp` image rebuild. It is **not a lane arm**:
it has no ladder or suite cells of its own, is never promoted customer-facing, and stays `zz-`. It
reuses `openmodelkit/LFM3-1.7B-Q4_K_M-llamacpp-OMK` at
`model_revision: fc7c656b72f4984b0745849fafbaae8606e917f2` (1.10 GB), boots on one DGX Spark
(`min_nodes: 1`, `max_nodes: 1`), and exists only to prove the new image's loader, chat template
and `/v1/chat/completions` serve line.

**Trigger — the next `littlecedar-llamacpp` rebuild.** The `build-upstream` leg of
[`.github/workflows/llamacpp-engine.yml`](../../.github/workflows/llamacpp-engine.yml) runs on its
weekly Monday schedule, on a push touching `recipes/explore/Dockerfile.llamacpp-upstream` or the
workflow on an `autofactory/**` branch, and on `workflow_dispatch`. It publishes
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-<short>-<YYYYMMDD>`; each such rebuild is the
vehicle's cue.

**Re-pin contract.** Resolve the new tag's digest, then set the recipe's `container:` line to
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-<short>-<YYYYMMDD>@sha256:<digest>`. It is
currently pinned to
`upstream-b80ec40-20261209@sha256:e0eb69dc7fcda5fdba9d1313ecf2ca3ee5bb995e62c6126456f137c2aba26b8b`.
Keep `entrypoint: ""` and the explicit `llama-server` command unchanged. The 2026-12-13 digest
re-resolution footnote below records the prior `upstream-b80ec40` tag move; the
[`recipes/explore/README.md`](../explore/README.md) move note records the 2026-12-16 move of this
vehicle into the Liquid AI lane.

**Acceptance check.** Validate the recipe and boot it on one DGX Spark:

```bash
HOME="$PWD/.local/sparkrun-home" sparkrun recipe validate --json recipes/liquidai/zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp.yaml
```

Then send one `POST /v1/chat/completions` request against the served model. A non-empty completion
plus a recorded boot receipt decides that the image serves; any validation, boot or completion
failure keeps or reverts the recipe to the previous digest.

## Control arm — `zz-liquidai-lfm3-1.7b-base-f16-llamacpp` (control; second boot 2026-12-22, local-conversion cells 2026-11-07)

The fine-tune control for this lane's LFM3 instruct pair: `LiquidAI/LFM3-1.7B-Base`, the same
tokenizer and conv+attention body without instruction training. It is retained as the lane's
explicit unpromoted control (`zz-`) while the treated pair is live, and retires with the treated
pair rather than being promoted. The pinned public-mirror arm ran its confirming second boot on
2026-12-22 (healthy, teardown-clean, OOM-clean, working pin unchanged) and stays `zz-`/unpromoted.
Recipe [`zz-liquidai-lfm3-1.7b-base-f16-llamacpp.yaml`](zz-liquidai-lfm3-1.7b-base-f16-llamacpp.yaml).

**Why an F16 GGUF and not a vendor mirror.** No first-party base GGUF exists —
`LiquidAI/LFM3-1.7B-GGUF` carries the *instruct* weights only (BF16/F16/NVFP4/Q4_K_M/Q5_K_M/Q6_K/Q8_0/
QAD-Q4_0), so the instruct mirror is exactly what a base control must not use. The recipe therefore
pins the public LFM Open License mirror `mradermacher/LFM3-1.7B-Base-GGUF` at revision
`d38a4ad4d8c96fe96100848c5bc0cc058c4f298b`, file `LFM3-1.7B-Base.f16.gguf` (3,466,626,464 B), via the
`:f16` selector. It is a conversion of `LiquidAI/LFM3-1.7B-Base`, distinct from the earlier
3,466,613,856 B local conversion that llama.cpp `6023692`'s own `conversion/lfm3.py` produced and
that was booted on 2026-11-07.

**Mirror template and raw completions.** The mirror artifact may embed a chat template, but the recipe
deliberately omits `--jinja` and serves raw `/v1/completions` only. A chat battery or tool suite would
measure the absence of a template endpoint, not the model.

**Where the file lives.** The public Hub repo `mradermacher/LFM3-1.7B-Base-GGUF` at revision
`d38a4ad4d8c96fe96100848c5bc0cc058c4f298b`. The runtime image's `llama-server` has no HTTPS support,
so on a host that is not pool-mounted prefill that revision into the shared pool
(`/mnt/beegfs/huggingface`) before launching; sparkrun's offline probe resolves the prefetched copy.
The recipe's `model:` names the mirror repo with the `:f16` selector.

**The cells this arm can honestly produce.** A base model has no chat template and no instruction
following, so the lane's house battery and tool suite would measure their own 400. The arm serves raw
completions, and its cells come from llama.cpp's own per-request `timings` — engine-native, the same
instrument class the lane's llama.cpp rule already names. Save this beside the receipt and run it
against the live serve (prompt is a ~2,000-token filler so pp is a real prefill, and
`cache_prompt: false` keeps it from being a cache hit):

```bash
cat > raw-ladder.py <<'EOF'
import json, statistics, threading, time, urllib.request
B, M = "http://<node>:8000", "LiquidAI/LFM3-1.7B-Base"
prompt = "the quick brown fox jumps over the lazy dog. " * 220
def one(n=128):
    body = json.dumps({"prompt": prompt, "n_predict": n, "temperature": 0,
                       "cache_prompt": False}).encode()
    r = urllib.request.urlopen(urllib.request.Request(
        B + "/v1/completions", body, {"Content-Type": "application/json"}), timeout=600)
    t = (json.load(r).get("timings") or {})
    return t.get("prompt_per_second"), t.get("predicted_per_second")
for c in (1, 10):
    cells, lock = [], threading.Lock()
    def work():
        got = one()
        with lock: cells.append(got)
    ts = [threading.Thread(target=work) for _ in range(c)]
    [t.start() for t in ts]; [t.join() for t in ts]
    pp = [x[0] for x in cells if x[0]]; tg = [x[1] for x in cells if x[1]]
    print(f"c={c}: pp {statistics.median(pp):.1f} t/s, tg {statistics.median(tg):.1f} t/s (n={len(cells)})")
EOF
python3 raw-ladder.py     # repeat at c=1 n=5 and quote medians, never one sample
```

`accuracy_status: n/a` — base weights, raw completions; a score from a chat battery would measure the
absence of a template, not the model. `tools/run-arm.sh` should not drive this arm either: its generic
branch runs the chat ladder and the standard suite, both of which address `/v1/chat/completions`.

**Second boot (2026-12-22, node-30, receipt `rcpt-ba0da5a19c5b`, task
`sparkrun_5b7c571477b2f4cc_f0d18ccc1a14`) — pinned public mirror.** The verification boot of the
pinned recipe (same `model`/`model_revision`/container digest, `parallel: 10` at `ctx_size: 32768`,
raw completions only) loaded
`mradermacher/LFM3-1.7B-Base-GGUF` snapshot `d38a4ad4d8c96fe96100848c5bc0cc058c4f298b`
(`LFM3-1.7B-Base.f16.gguf`), reported `n_slots = 10, n_ctx_slot = 32768, kv_unified = 'true'`,
and listened on `http://0.0.0.0:8000`. Boot verdict **healthy**, teardown **clean**, OOM verdict
**clean**, TTR 13.5 s. Serve log harvested at
`run-e300c695e7a1/serve-live-node-30-sparkrun_5b7c571477b2f4cc_f0d18ccc1a14_solo.log`;
receipt path `~/benchmarks/liquidai-20261222/zz-liquidai-lfm3-1.7b-base-f16-llamacpp/`.

**Acceptance cell (tied to `rcpt-ba0da5a19c5b`):**

| cell | result |
|---|---|
| boot health (pinned mirror) | healthy — pinned snapshot loaded, 10 slots at 32,768 ctx, `/v1/models` ready |
| teardown / oom | clean / clean, TTR 13.5 s |
| raw-completion c1/c10 pp/tg | not captured in this receipt (readiness probe only, prompt eval 11 tokens); the 2026-11-07 cells below are the earlier local conversion and are not reproduced for the pinned mirror |

**Measurement (2026-11-07, `.30`, task `sparkrun_8570e971ede06a8c_1bf4b73daabb`) — earlier local
conversion, not the pinned mirror.** First boot, `raw-ladder.py` against the live serve, medians of
five runs per cell, `cache_prompt: false`. These cells came from the earlier 3,466,613,856 B local
conversion (`7bca5038…`), not the pinned public mirror
`mradermacher/LFM3-1.7B-Base-GGUF@d38a4ad4…`; they remain labelled as historical local-conversion
cells:

| cell | pp t/s | tg t/s |
|---|---:|---:|
|c1 (n=5)|10,197.23|63.77|
|c10 (n=5)|2,270.66|37.48|

`prompt_n` 2201, `predicted_n` 128 — engine-native timings, so the cells are the model's own
prefill and decode rather than a harness's view. The pinned recipe serves `parallel: 10` at
`ctx_size: 32768`, so `c10` is a real ten-slot batching cell; the earlier `parallel: 1` reading was
stale and is corrected. `accuracy_status: n/a` is recorded for the reason above — the house and
tool batteries speak chat and would score a missing template. Receipt
`~/benchmarks/tp12-20261107/zz-liquidai-lfm3-1.7b-base-f16-llamacpp/`. No instruct comparison is
claimed from these numbers alone: the instruct arms were measured under `llama-benchy`'s depth-0
shape, and a base decoder's `tg` over a filler prompt is not the same measurement.

**Launch (second boot confirmed 2026-12-22):**

```bash
sparkrun run recipes/liquidai/zz-liquidai-lfm3-1.7b-base-f16-llamacpp.yaml -H <node> --cluster WOPR
```

## Audio arm — `zz-liquidai-lfm3-audio-2b-llamacpp` (booted 2026-11-07)

The family's speech member — `LiquidAI/LFM3-Audio-2B`, ASR and TTS in one 2B hybrid
conv+attention body. Recipe
[`zz-liquidai-lfm3-audio-2b-llamacpp.yaml`](zz-liquidai-lfm3-audio-2b-llamacpp.yaml); it keeps `zz-`
until a second boot reproduces the cells.

**Measurement (2026-11-07, `.35`, port 8022, F16 body + F16 projector).** One fixture, the drama-3
render, one boot:

| cell | result |
|---|---|
| ASR | `/v1/audio/transcriptions` 200 in **0.589 s**, **WER 0.000** against the known text (ceiling 0.25) — exact transcript |
| TTS | `/tts` 200 in **1.596 s** → 238,124 B WAV, **24 kHz mono 16-bit, 4.96 s**, peak 0.63 FS |
| round trip | 200 in **0.464 s**, **WER 0.000** against the text asked for (ceiling 0.40) |

Footprint, both readings rather than whichever flatters: **cgroup 1.14 GiB** for the container;
`llama-server`'s own `VmHWM` 1,223,532 kB (≈ 1.17 GiB) against a whole-container sample of 1,499,716
kB (≈ 1.43 GiB) that includes the shell and sampler around it. The cgroup number is the arm's cost;
the wider sample is what a co-tenant would see. Receipt
`~/benchmarks/tp12-20261107/zz-liquidai-lfm3-audio-2b-llamacpp/`.

**Two facts the boot surfaced.** The engine logs an **"audio input experimental"** warning on this
build: the endpoints work and are measured, but upstream treats the path as such, so an upstream
change may move it without a version bump this lane notices. And the load line names
`LFM3-Audio-2B-BF16.gguf` although the recipe asks for `:F16` — the repo ships `F16` and `BF16` at an
identical 3,466,624,544 B, so `:F16` resolved the BF16 name first. Same bytes, no measurement impact,
recorded because a receipt that silently disagreed with its own load line would be a trap later.

**Fixture honesty, unchanged by a pass.** One clean sentence from one voice, no accent, noise,
overlap, long-form or second language; the round trip is bounded by the same model on both ends, so it
measures mutual intelligibility of its own render — never a MOS. A 0.000 here says the towers are
wired and this clip was heard, not that the arm is a good transcriber.

**Route decided from evidence, and it is the server — not the card's `llama-tts` script.** The card
documents `llama cli --audio` and a `llama-tts -o out.wav` binary; this image ships neither
(`/usr/local/bin` holds `llama-server` and `llama-cli` only), so a script arm would be unrunnable and
an image build would be unjustified. What the pin actually contains, read before authoring:

| evidence | reading |
|---|---|
| GGUF `general.architecture = lfm3`, 24 blocks, 128,000 ctx, 2,048 embed | the decoder is the same `lfm3` body the text arms already load |
| projector GGUF `general.architecture = clip`, `clip.has_audio_encoder = 1`, 285M | audio goes in through the ordinary mtmd media path, not a bespoke one |
| GGUF carries `tokenizer.chat_template` (9,328 B) **and** `chat_template.tts` (875 B, language-name map) | the renderer the endpoints need ships in the file |
| `tools/server/server.cpp` at `6023692` registers `POST /v1/audio/transcriptions`, `POST /tts`, WS `/v1/realtime` | both directions are HTTP surface of the pinned server |
| `common/chat.cpp` at the pin has `lfm3_asr_system_prompt()` (ISO code → language name, auto-detect when absent) and `common_chat_get_tts_prompt()` reading the model's `tts` template; `server-context.cpp` names **LFM3-Audio** as the model that renders its TTS prompt from that template | first-class support for this family, not a generic audio toy |
| binary strings: `/v1/audio/speech` absent, `/tts` present, no `llama-tts` executable | TTS is `/tts`, not the OpenAI speech route, and not a second process |

So the arm is a server recipe: `--mmproj` beside the weights, ASR at
`/v1/audio/transcriptions`, TTS at `/tts`. F16 weights and F16 projector on purpose — this is the
lane's measurement arm for speech, and quantisation noise has no business in a word-error-rate cell.

**Cells, and what they can assert.** [`tools/audio-asr-tts-probe.py`](../../tools/audio-asr-tts-probe.py)
runs three against one boot:

| cell | request | asserts |
|---|---|---|
| `asr` | multipart `/v1/audio/transcriptions` with the drama-3 clip | transcript scores **WER ≤ 0.25** against the sentence the clip is known to speak |
| `tts` | `POST /tts {"input": <that sentence>, "lang": "en", "response_format": "wav"}` | a RIFF/WAVE body with a real duration, a sample rate and non-silent PCM — not an HTTP 200 |
| `roundtrip` | the synthesised wav back through the ASR endpoint | **WER ≤ 0.40** against the text it was asked to speak |

Falsifiers, all in the tool's `--selftest`: a transcript produced without hearing the audio scores
1.0 against the ground truth and fails the cell; a round trip whose transcript is a paraphrase crosses
its threshold; silence is rejected by the wav check rather than counted as speech; a server that
answers `/tts` with 501 "does not support audio generation" surfaces that body instead of a null.

**Cannot prove.** This is one clean sentence from one voice. It says nothing about accent, noise,
overlap, long-form or another language, and the round trip is bounded by the same model on both
ends, so it measures mutual intelligibility of its own render — never a MOS or a listener's verdict.
A low WER here is the arm being alive and hearing one fixture, not an ASR benchmark. The media lane's
whistle chain is the reference instrument when renders have no ground-truth text.

**`accuracy_status: n/a`** for the house battery for the same reason as the omni arm: the battery
speaks chat tool-calling and cannot address a speech arm.

```bash
python3 tools/audio-asr-tts-probe.py --selftest        # offline stub, ~1 s

# the cells
python3 tools/audio-asr-tts-probe.py \
  --base-url http://<node>:8022 \
  --wav ~/benchmarks/omni-repin-20261107/drama-weights/drama.wav \
  --statement "The quarterly report is due on Thursday, so please finish it by noon." \
  --lang en --json ~/benchmarks/tp12-$(date +%Y%m%d)/zz-liquidai-lfm3-audio-2b-llamacpp/asr-tts.json
```

**Launch (ready for the operator's next `.30` slot):**

```bash
sparkrun run recipes/liquidai/zz-liquidai-lfm3-audio-2b-llamacpp.yaml -H <node> --cluster WOPR
```

## Vision arm — `zz-liquidai-lfm3-vl-2b-llamacpp` (booted 2026-11-07)

`LiquidAI/LFM3-VL-2B` — the lane's 1.7B body plus a 189M vision tower, the vendor's Q4_K_M weights
and the release's smallest projector (Q8_0). Recipe
[`zz-liquidai-lfm3-vl-2b-llamacpp.yaml`](zz-liquidai-lfm3-vl-2b-llamacpp.yaml). It keeps `zz-` until
a second boot reproduces the cells below.

The second-boot verification hook is provided by
[`mods/vl-second-boot`](mods/vl-second-boot/README.md). It runs the image and
no-image probe after readiness and harvests `vl.json`, `serve.log`, and
`probe.log` with the factory boot receipt. The first factory boot on 2026-12-23
was healthy, but the hook looked for the serving container with local `docker ps`
on the control machine instead of reaching the selected node over SSH. It exited
before running the probe, so no second-boot VL receipt or promotion decision was
produced. The hook now uses `SPARKRUN_HEAD_HOST` for the node-side container and
log operations; a confirming boot has not yet been recorded.

**Measurement (2026-11-07, `.35`, task `sparkrun_7811ff72bdbb3263_72e5480a15ca`, port 8023).** One
synthetic 512×512 solid-colour fixture, `temperature 0`, `cache_prompt: false`, engine-native
timings:

| cell | image + text | text only |
|---|---:|---:|
| prefill | **1546.67 t/s** | 767.39 t/s |
| decode | **144.35 t/s** | 143.48 t/s |
| image tokens | **258** | — |
| reply | "single, uniform solid blue color…" | "I don't see an image attached…" |

Image prefill runs at **0.496×** the text-only rate — the tower's encoder work is what the picture
costs. 258 tokens is **1.6 %** of the served 16384 window, so **63** images fit beside one prompt at
this resolution. Footprint: **0.87 GiB** resident in the container (trunk 1,099,627,808 B +
203,031,872 B projector), `n_ctx` 16384, **1 slot**. Receipt
`~/benchmarks/tp12-20261107/zz-liquidai-lfm3-vl-2b-llamacpp/`.

**The first run's empty reply was the instrument, not the arm.** At the old 64-token default this
model spent the whole budget in `reasoning_content` and returned 200 with empty `content`, so the
probe failed a healthy serve. `tools/vl-arm-probe.py` now defaults to `--max-tokens 512` and reports
that shape as an instrument warning carrying the budget, the reasoning length and the finish reason —
only empty content *with* empty reasoning is a failed cell.

**Cells this arm produces, and nothing more.** No image-quality instrument exists here
(§Instruments), so the arm is measured on cost and acceptance:

| cell | instrument | asserts |
|---|---|---|
| image cost | [`tools/vl-arm-probe.py`](../../tools/vl-arm-probe.py): the same prompt twice, with and without the picture | `usage.prompt_tokens` difference = the image's token cost; `n_ctx` ÷ cost = how many images fit |
| prefill / decode | the engine's own per-request `timings`, `cache_prompt: false` | image prefill t/s against text-only prefill t/s (the ratio is what an image costs in wall time), plus decode parity |
| footprint | the boot's serve log, parsed — `model size`, `KV self size`, `model buffer size` | resident trunk + tower and KV for the served window, measured not estimated |
| acceptance | the same probe | the `image_url` part was taken and the reply was non-blank |

**What acceptance is not.** A model that ignored the image answers non-blank too, so a pass here
proves the request was served, never that it was understood. This arm passed the control honestly —
asked with no image attached it said "I don't see an image attached", which is the behaviour the omni
arm below got wrong. The fixture is a synthetic solid colour from `tools/synthetic_png.py` — the same
patch grid a photograph presents to the tower, so token count and prefill cost are fair; flat pixels
say nothing about answering photographic content. `accuracy_status: n/a`, and no standard-suite
number is claimed: that suite is text tool-calling.

```bash
python3 tools/vl-arm-probe.py --selftest        # offline stub, ~1 s
python3 tools/vl-arm-probe.py \
  --base-url http://<node>:8023 \
  --prompt "Describe this image in one sentence." --max-tokens 512 \
  --serve-log ~/benchmarks/tp12-$(date +%Y%m%d)/zz-liquidai-lfm3-vl-2b-llamacpp/serve.log \
  --json ~/benchmarks/tp12-$(date +%Y%m%d)/zz-liquidai-lfm3-vl-2b-llamacpp/vl.json
```

**Launch (ready for the operator's next `.35` slot):**

```bash
sparkrun run recipes/liquidai/zz-liquidai-lfm3-vl-2b-llamacpp.yaml -H <node> --cluster WOPR
```

## `liquidai-lfm3-omni-2b-llamacpp` (promoted 2026-12-22; first boot 2026-11-07)

`LiquidAI/LFM3-Omni-2B` — vision and speech in, through one 475M projector that carries both towers
(the GGUF reads `clip.has_vision_encoder = 1` **and** `clip.has_audio_encoder = 1`, arch `lfm3`, so
this pin loads it). Recipe [`liquidai-lfm3-omni-2b-llamacpp.yaml`](liquidai-lfm3-omni-2b-llamacpp.yaml).
Promoted from `zz-` after its confirming second boot on 2026-12-22 reproduced both cells on the
pinned revision `d508b88f…` and container digest `sha256:54a20333…`; second-boot receipt
`~/benchmarks/liquidai-20261222/zz-liquidai-lfm3-omni-2b-llamacpp/` (`REPORT.md`, `serve.log`,
`vl.json`, `asr-tts.json`, `footprint.log`).

**First-boot measurement (2026-11-07, `.35`, task `sparkrun_3c7350680b8ab93f_133f565f8169`, port 8024).**
`/props` reports `modalities: vision, video, audio` all true — the projector's both towers are live.

| cell | image + text | text only |
|---|---:|---:|
| prefill | **1524.64 t/s** | 775.87 t/s |
| decode | **152.18 t/s** | 151.06 t/s |
| image tokens | **258** (0.509× prefill cost) | — |
| reply | image description | **an invented image description** |

**The difference worth recording:** asked with no image attached, this arm described one anyway,
while the VL arm above answered "I don't see an image attached". Same tower family, same fixture, same
prompt — so performance cells do **not** transfer a hallucination tendency between the two arms, and
this is exactly the kind of thing an acceptance-only instrument cannot score.

**Speech half, and it is reachable here.** `tools/audio-asr-tts-probe.py` against the same port:

| cell | result |
|---|---|
| ASR | 200 in 0.192 s, **WER 0.000** against the drama fixture's text (ceiling 0.25) — exact transcript |
| TTS | 200 in 0.934 s → 222,764 B WAV, 24 kHz mono 16-bit, **4.64 s**, peak 0.44 FS |
| round trip | 200 in 0.300 s, **WER 0.000** against the text asked for (ceiling 0.40) |

Footprint **0.87 GiB** container resident with the Q4_K_M body (1,099,630,080 B) and the 506,842,528 B
projector. Receipt `~/benchmarks/tp12-20261107/zz-liquidai-lfm3-omni-2b-llamacpp/`.

**The finding this boot buys:** the *same* drama fixture that d1-Omni's `/v1/systemone` tokenised as
text (364,286 tokens, 500) transcribes **exactly** here, through `/v1/audio/transcriptions`. So the
d1-Omni audio gap was the decision surface, not the audio tower — recorded in the decision lane with
this arm as the cross-check.

**Second-boot confirmation (2026-12-22, `.35`, task `sparkrun_b8fc8a155b213d1e_bc26793ac9b8`,
port 8024).** Receipt `~/benchmarks/liquidai-20261222/zz-liquidai-lfm3-omni-2b-llamacpp/`.
`/props` again reports `modalities: vision, video, audio` all true.

| cell | 2026-11-07 baseline | 2026-12-22 second boot | decision |
|---|---:|---:|---|
| image prompt / cost | 275 / **258 tokens** | 275 / **258 tokens** (0.618× text-only prefill) | same cost, pass |
| image prefill / decode | 1524.64 / 152.18 t/s | 1381.47 / 139.42 t/s | acceptance non-blank, pass |
| text-only prefill / decode | 775.87 / 151.06 t/s | 854.01 / 145.65 t/s | pass (no-image control again invented a description) |
| audio ASR WER | 0.000 (0.192 s) | **0.000** (0.219 s, ceiling 0.25) | pass |
| `/tts` | 222,764 B, 4.64 s @ 24 kHz | **230,444 B, 4.8 s, 24 kHz mono 16-bit, peak 0.50** | pass, real WAV |
| round-trip WER | 0.000 (0.300 s) | **0.000** (0.165 s, ceiling 0.40) | pass |

Footprint **1.35 GiB** container cgroup `memory.current` (1,451,302,912 B), node used **9.1 GiB** of
121 GiB, `nvidia-smi` `[N/A]` on GB10; serve log `no_memory_lines` at default verbosity. Workload
stopped cleanly on `.35` and the lease was released. Verdict: **pass — promoted to
`liquidai-lfm3-omni-2b-llamacpp.yaml`.**

**Two cells, one boot**, which is the whole point of the row:

| half | instrument | what it asserts |
|---|---|---|
| vision | `tools/vl-arm-probe.py`, port 8024 | image token cost, image-vs-text prefill, footprint from the serve log, acceptance |
| speech | `tools/audio-asr-tts-probe.py` against the same port | `/v1/audio/transcriptions` WER on the drama fixture, `/tts` returns real audio, round-trip WER |

**The audio half was measured, not assumed — and it works here.** d1-Omni-2B's `/v1/systemone`
refused the same fixture on this build by tokenising the base64 as text (364,286 tokens, 500). This
arm asks the generative path instead and comes back exact: ASR WER 0.000, TTS a real 4.64 s wav,
round trip WER 0.000. So the missing piece in the decision lane was that endpoint's media handling,
not the audio tower — the cross-check the d1 arm's gap needed.

`accuracy_status: n/a` for vision for the same reason as the arm above, and the audio cells still
score one known-text fixture only: exact on this sentence says the towers are wired, not that the
model is a good transcriber.

```bash
python3 tools/vl-arm-probe.py --base-url http://<node>:8024 --serve-log <receipt>/serve.log \
  --json <receipt>/vl.json
python3 tools/audio-asr-tts-probe.py --base-url http://<node>:8024 \
  --wav ~/benchmarks/omni-repin-20261107/drama-weights/drama.wav \
  --statement "The quarterly report is due on Thursday, so please finish it by noon." \
  --lang en --json <receipt>/asr-tts.json
```

**Launch:**

```bash
sparkrun run recipes/liquidai/liquidai-lfm3-omni-2b-llamacpp.yaml -H <node> --cluster WOPR
```

**Weights must be in the pool — the image cannot fetch them.** Both repos were absent from the shared
cache and the runtime image's `llama-server` has no HTTPS support, so a launch on a cold pool dies in
about 9.5 s with `HTTPS is not supported` rather than downloading. Prefilled before these boots:
`LFM3-VL-2B-Q4_K_M.gguf` 1,099,627,808 B + `mmproj-LFM3-VL-2B-Q8_0.gguf` 203,031,872 B, and
`LFM3-Omni-2B-Q4_K_M.gguf` 1,099,630,080 B + `mmproj-LFM3-Omni-2B-Q8_0.gguf` 506,842,528 B, both with
`refs/main` written to the pinned heads. A stale `sparkrun` claim also refused the omni's first launch
and was reconciled (`.35`, one container at a time). Same rule as every pool-mounted arm: prefill
first, then launch.

## liquidai-d1-2b-q8-systemone-llamacpp

| field | value |
|---|---|
| repo id | `LiquidAI/d1-2B-GGUF` — `d1-2B-Q8_0.gguf`, 1,846,240,576 B, pinned `4a181094…`; projector `mmproj-d1-2B-Q8_0.gguf`, 203,031,584 B (`clip.vision.projector_type = lfm3vl`) |
| recipe | [`liquidai-d1-2b-q8-systemone-llamacpp.yaml`](liquidai-d1-2b-q8-systemone-llamacpp.yaml) — llama.cpp, TP=1, one node, port 8020 |
| image | `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261208@sha256:54a20333…` — llama.cpp `b80ec40` (2026-12-08 CUDA 13.5.0 rebuild). Upstream documents d1 from **b11960 / v0.8.0** on; this ref also carries the lfm3-d1 decision path itself (`tools/server/server-decision.cpp`, `is_lfm3_d1`) and the `lfm3vl` projector (both checked at `6023692`, the build this arm measured on) |
| accuracy | `—` — **no accuracy instrument matches this arm.** `tool-eval-bench --decision-bench-only` replays the Typed Decisions/JEV case set, while d1 answers only the vendor's `noul`/`choice`/`score` contract, so a score from it would measure the instrument. The recipe declares `metadata.decision_accuracy: none` and `tools/run-arm.sh` records `accuracy_status: n/a` with that reason instead of running it |
| API | `/v1/systemone` — choice / score / noul over a text or JSON state, pictures and video; one forward pass per case, calibrated probabilities, **no generated tokens**, no chat surface |
| status | **MEASURED 2026-11-07** (`.30`, campaign driver, rc=0, 69 s) — ladder cells and the `/v1/systemone` semantic gate below; accuracy stays `—` because the declaration held, not because a run failed |

**Measurement (2026-11-07).** First boot on `.30` through the campaign driver, rc=0 in 69 s.
Receipt `~/benchmarks/d1-20261107/receipts/liquidai-d1-2b-q8-systemone-llamacpp.json`, window
`~/benchmarks/tp12-20261107/liquidai-d1-2b-q8-systemone-llamacpp/`, probe
`~/benchmarks/d1-20261107/systemone-probe.json`.

| cell | requests / decisions | req/s | decisions/s | ttft p50 / p95 |
|---|---|---:|---:|---:|
|c1|100/100 · 500/500|**9.204**|46.02|107.3 / 111.0 ms|
|c2|100/100 · 500/500|9.609|48.05|208.2 / 212.0 ms|
|c5|100/100 · 500/500|9.641|48.20|518.4 / 525.5 ms|
|c10|100/100 · 500/500|9.641|48.20|1036.9 / 1047.3 ms|

Throughput is flat from c2 while ttft scales ~linearly with offered concurrency: **one slot
queues, it does not batch** — the shape the lane predicts for every decision arm, and here it is
the `no_batching = is_lfm3_d1()` line doing it. Every rung returned every decision (500/500), so a
cell is a measurement and not a survivor rate.

**The semantic gate passed on the vendor's own body.** `POST /v1/systemone` with
`{"state": <first JEV-split case>, "questions": …, "model": "LiquidAI/d1-2B-Q8_0"}` answered
**HTTP 200 in 0.179 s** with top keys `model` / `answers` / `usage` and **five typed answers**:
`action` choice `continue` 0.9037, `needs_review` noul 0.0201, `outcome` choice `success` 0.8518,
`risk` score 1.0 confidence 0.585, `urgency` score 1.0 confidence 0.635. No schema error, no
generated tokens.

**The declared accuracy gap held in the receipt, not just in the recipe.** `house.yaml` carries
`accuracy_status: n/a — …`, `teb-decision.log` carries the reason, and no numeric score appears
anywhere in the window — which is the point: an arm with no matching instrument says so instead of
borrowing one.

**The semantic contract the first boot had to confirm** (read from the vendor card and llama.cpp
source, not from a run here):

- Body is the vendor's own `{"state": <text or null>, "questions": {"<id>": {"type":
  "noul"|"choice"|"score", "instructions": "...", "criteria": {...} or [...]}}}`, with
  `images` / `files` data-URIs beside `state` when a case carries media; `state` may be `null`
  when the media is the whole state. That envelope is exactly what `tools/decision-ladder.py
  --api systemone` forwards, which is why the ladder can address this arm. What is narrower is
  the question contract: `noul` / `choice` / `score` only — the card lists multiple choice,
  extraction, estimates and boxes as unsupported, and the Typed Decisions case set exercises
  the wider one.
- A 200 body is an `answers` map keyed by question id. `tools/decision-ladder.py --api systemone`
  counts `body["answers"]` against `len(questions)` per request and prints a cell FAILED when they
  disagree, so a wrong response shape reads as a failed cell rather than as a rate.
- The head is a **typed decision, not logits over the vocabulary**: llama.cpp reads it from the
  GGUF's own decision metadata, renders the model's own `systemone` template, and answers in one
  forward pass. The pinned file carries `lfm3.decision.type = lfm3-d1` — the key that selects the
  `is_lfm3_d1()` path in `server-decision.cpp` — plus a calibration temperature per question type
  (`lfm3.decision.temperature.{noul,choice,score}`, all `1.3373984` in this export). It serves one slot and sets `no_batching = is_lfm3_d1()` — the
  short convs hold no per-sequence state to separate a batch — so offered concurrency queues.
- `-b 8192 -ub 8192` is a **correctness** knob: one question is read in a single prefill batch, and
  a picture may take up to half of `-ub` (4096 tokens). A state that overflows the batch is
  truncated, not queued.
- The recipe declares `mmproj:` rather than a literal `--mmproj`, because sparkrun resolves the
  projector beside the staged GGUF and injects the flag (`runtimes/llama_cpp.py`
  `_inject_mmproj`). A text-only case does not need it; an image or video case does.

Lane instruments, and the one that does not apply:

```bash
# cells: the lane's own concurrent ladder, the vendor's schema, one case per request
python3 tools/decision-ladder.py --api systemone --base-url http://<node>:8020 \
  --model LiquidAI/d1-2B-Q8_0 --cases <vendored test split>.jsonl \
  --concurrency 1,2,5,10 --runs 5 --json ladder.json
# vendor smoke, straight from the card: three question types over one text state
curl http://<node>:8020/v1/systemone -H 'Content-Type: application/json' -d '{
  "state": "I was charged twice this month, please refund one of them.",
  "questions": {
    "refund": {"type": "noul", "instructions": "Is the customer asking for a refund?"},
    "team": {"type": "choice", "instructions": "Which team should handle this?",
             "criteria": {"billing": "Charges, refunds, invoices",
                          "technical": "App or site faults"}},
    "urgency": {"type": "score", "instructions": "How urgent is this?",
                "criteria": ["Can wait", "Today", "Blocking customer now"]}}}'
```

`uvx tool-eval-bench@2.8.0 --decision-bench-only` is **not** one of them: it speaks
`/v1/systemone` but replays the Typed Decisions/JEV case shape, so it would score the instrument's
incompatibility. Until an instrument that speaks d1's body exists, this arm carries cells and no
accuracy number — an honest gap, marked as one in the receipt.

## zz-liquidai-d1-omni-2b-q8-systemone-llamacpp

| field | value |
|---|---|
| repo id | `LiquidAI/d1-Omni-2B-GGUF` — `d1-Omni-2B-Q8_0.gguf`, 1.846 GB, pinned `36707287…`; projector `mmproj-d1-Omni-2B-Q8_0.gguf`, 0.33 GB |
| recipe | [`zz-liquidai-d1-omni-2b-q8-systemone-llamacpp.yaml`](zz-liquidai-d1-omni-2b-q8-systemone-llamacpp.yaml) — llama.cpp, TP=1, one node, port 8020 |
| image | `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261210@sha256:c6eddf71…` — the recipe pin, the same build the d1 text arm runs |
| arch | **verified before authoring, and it is not what the name suggests:** the GGUF's `general.architecture` reads `lfm3` (not `lfm3_omni`), with `lfm3.decision.type = lfm3-d1-omni`; the image's `llama-server` carries `lfm3-d1-omni`, `input_audio`, `lfm3a`, `lfm3vl` and `systemone` in its strings, so upstream's decision endpoint and the LFM3 audio encoder are both in this ref |
| accuracy | `—` — same declaration as the text arm (`metadata.decision_accuracy: none`): the house battery speaks chat, the JEV case set speaks another schema, and `run-arm.sh` records `accuracy_status: n/a` rather than a score over the wrong instrument |
| API | `/v1/systemone` — typed decisions over a **text, JSON, image, video or spoken** state; the audio path is the surface this arm exists to probe |
| status | **booted 2026-11-07 (`.35`, task `sparkrun_484956f99d685e0f_38adfbf5198a`)** on the earlier build — text path measured below, audio path failed there; **retest pending on the pinned `upstream-b80ec40-20261210` build**, keeps `zz-` until the audio acceptance cell passes |

**Measurement (2026-11-07, `.35`, task `sparkrun_484956f99d685e0f_38adfbf5198a`).** The typed path
behaves like its text sibling, slightly under it:

| cell | req/s | decisions/s | ttft p50 |
|---|---:|---:|---:|
|c1|8.868|44.34|112.8 ms|
|c2|9.316|46.58|—|
|c5|9.399|47.00|—|
|c10|9.458|47.29|1050.8 ms|

500/500 decisions parsed. Every cell sits 0–4 % below
[`liquidai-d1-2b-q8-systemone-llamacpp`](liquidai-d1-2b-q8-systemone-llamacpp.yaml) — the omni body is
the same head on a larger checkpoint, so this is a floor, not a regression story.

**The audio cell failed on the 2026-11-07 build, and that failure was the finding.** Served on that
build, `/v1/systemone` did take the request and answered a schema-valid decision — but it tokenized
the WAV's base64 as **text**, 364,286 tokens against the recipe's 8192-token window, and returned 500
rather than a decision. The endpoint did not decode `input_audio` in that llama.cpp ref even though
the projector loaded and the binary carried `input_audio` and `lfm3a`. **The currently pinned
`upstream-b80ec40-20261210` build addresses that blocker in its source:** at upstream `b80ec40`,
`tools/server/server-decision.cpp` has `decision_is_spoken` for an `input_audio` instruction,
`decision_load_image` accepting `data:audio/...`, and `MTMD_INPUT_CHUNK_TYPE_AUDIO` handling in the
decision endpoint. The served audio acceptance cell has **not yet been rerun** on this pinned build,
so the arm keeps `zz-` and makes no audio claim until `tools/omni-audio-probe.py` returns HTTP 200
with a schema-valid `choice` matching the text control; a failed or still text-tokenized cell
retires the arm via ranked conservation. (Text `type:choice` answers `{choice: yes, confidence
0.978}`; `type:noul` answers a probability `{noul: 0.9439}` — the probe reads both shapes and never
invents a label for the second.)

**Decision (2026-12-22): hold as a `zz-` probe on the named upstream dependency, with the recheck
trigger being the pinned-build audio acceptance cell.** The dependency is llama.cpp's mtmd
`input_audio` handling in the decision endpoint, which the pinned `b80ec40` ref statically carries;
the arm stays `zz-` until that cell runs. A passing cell promotes the arm (drop `zz-`, record the
measured cell); a failing or still text-tokenized cell retires it via ranked conservation.

**What the audio cell can and cannot assert.** It proves acceptance and
consistency — the endpoint takes a spoken state (an `input_audio` content part carrying a base64 WAV)
through the same media path images use, answers with a schema-valid typed decision inside the served
window, and gives the **same answer as the same statement typed out**. That last one is the real
falsifier: a decoder that ignored the audio would answer from the question alone, while a decoder fed
garbage would disagree with its own text control. It does not prove transcription fidelity, WER,
robustness to accent or noise, or that an agreeing answer came from the speech rather than a language
prior on the question. One fixture sentence is not an audio benchmark.

**Probe.** [`tools/omni-audio-probe.py`](../../tools/omni-audio-probe.py) sends both cells and compares
them: the acceptance cell asks a `type:choice` question (a label, so `--expect` can hold or miss), and
a second `noul` cell records the probability and its direction — the endpoint answers noul with a
number, never a label. A non-200 audio cell carries the endpoint's own body into the result and prints
it, so the 2026-11-07 token-count 500 above is the recorded output rather than a silent null. `--selftest` covers
both answer shapes plus agree, disagree, audio-400, audio token-flood and a non-WAV fixture. The
fixture is the drama-3 render already on the head — it speaks

> "The quarterly report is due on Thursday, so please finish it by noon."

```bash
python3 tools/omni-audio-probe.py --selftest          # offline, ~1 s
python3 tools/omni-audio-probe.py \
  --base-url http://<node>:8020 \
  --wav ~/benchmarks/omni-repin-20261107/drama-weights/drama.wav \
  --statement "The quarterly report is due on Thursday, so please finish it by noon." \
  --question "Is the quarterly report due on Thursday?" --expect yes \
  --json ~/benchmarks/tp12-$(date +%Y%m%d)/zz-liquidai-d1-omni-2b-q8-systemone-llamacpp/omni-audio.json
```

The text arm's ladder and its `/v1/systemone` semantic gate apply unchanged to this arm's typed path;
only the audio cell needs the probe.

**Launch (ready for the operator's next `.30` slot):**

```bash
sparkrun run recipes/liquidai/zz-liquidai-d1-omni-2b-q8-systemone-llamacpp.yaml -H <node> --cluster WOPR
```

## Declined updates

### Update finding `a2e5a4dc8209` — `superiilab/Sii-LFM3-1.7B-Vortecks-Abliterated-Q4_0` (declined 2026-12-22)

The `D:newer-quantisation` finding proposes replacing
[`liquidai-lfm3-1.7b-q4km-llamacpp.yaml`](liquidai-lfm3-1.7b-q4km-llamacpp.yaml)'s vendor pin
`LiquidAI/LFM3-1.7B-GGUF:Q4_K_M` with
`superiilab/Sii-LFM3-1.7B-Vortecks-Abliterated-Q4_0`. It is **not adopted**:

| item | evidence |
|---|---|
| checkpoint identity | `superiilab/Sii-LFM3-1.7B-Vortecks-Abliterated-Q4_0` (HF head sha `56cc76c01020c20acd35d05b9a41f29c2099c6d2`, lastModified `2026-12-22T12:01:17Z`, 0 downloads, 0 likes) is an abliterated ("heretic") Q4_0 derivative of `Vortecks/LFM3-1.7B-Heretic-Abliterated-GGUF` @ `d41a069845366e4770c12c104c1dff19ce7fe853`, not a newer quantisation of the pinned vendor weights. Swapping would change model identity and behavior. |
| format / runtime support | the repo contains no `.gguf`: its file tree is only `.gitattributes`, `LICENSE`, `README.md`, `assets/capsule-banner.png` and a single 157 MB `LFM3-1.7B-Vortecks-Abliterated-Q4_0-from-Q4_K_M.siic` capsule. Reconstructing the GGUF requires the macOS/Apple-Silicon-only "Sii Unfold v0.5.1" client, so llama.cpp on the DGX Spark Linux node cannot download or serve it. |
| receipt | the lane is explicitly the vendor's own Q4_K_M GGUF arm; swapping would invalidate the arm's 2026-12-13 measured receipt (`rcpt-f98328cd0d2f`). |

`recipes/liquidai/liquidai-lfm3-1.7b-q4km-llamacpp.yaml` is unchanged:
`model: LiquidAI/LFM3-1.7B-GGUF:Q4_K_M`,
`model_revision: cd0c74c575b5c416f3011b5b4c298077f26ca8c2`, and its container digest stay exactly as
they are. The finding is suppressed in `tools/recipe-updates-accepted.json`, and an archival
tombstone at
[`attic/liquidai/zz-declined-superiilab-sii-lfm3-1.7b-vortecks-abliterated-q4_0.yaml`](../../attic/liquidai/zz-declined-superiilab-sii-lfm3-1.7b-vortecks-abliterated-q4_0.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

## Fine-tuning

`finetuning/` is where the toolkit survey lands — one entry per toolkit that can actually train an
`lfm3` custom-code, conv-hybrid stack on aarch64/Blackwell, with the blocker that decided it. See
[`finetuning/README.md`](finetuning/README.md). Position as of 2026-11-03: the
`transformers`+`peft`+`trl` reference path is **usable** and was measured on CPU; Axolotl 0.21.1 is a
usable patch with `sample_packing: false`; five other candidates are rejected with their failing gate
recorded. The binding constraint is not the conv layers — it is that `lfm3` ships outside
`transformers` entirely and its custom code needs `transformers>=5.18.0` (5.15/5.16 load but fail on
the first forward, 5.17.0 fails at config load).

**Repin measured 2026-12-13; speech cells 2026-11-07.** ABBA pair against the prior digest `sha256:54a20333…`, two healthy legs per side: candidate `sha256:e0eb69dc…` matched the baseline at C1 65.69 vs 65.08, C2 118.90 vs 119.43, and C5 245.27 vs 244.71 tg t/s (all inside the 5% tolerance), with identical quality axes (bfcl 1.0, contract 1.0, hard 0.5, house 0.5, needle 0.5; the 8192 depth truncates at 4096 completion tokens in both), OOM clean, ttr 13.3 s. The arm's actual deliverable is the audio probe, measured 2026-11-07: ASR WER 0.000, `/tts` 4.96 s WAV, round-trip WER 0.000. The digest change is performance-neutral and the audio cells are unchanged; this ships as a pin-line probe, so C1–C10 stay `—` (a text decode rate is not this arm's instrument).

**Repin measured 2026-12-13 on the earlier local conversion (`7bca5038…`); instrumented, all four ABBA legs healthy.** Candidate `sha256:e0eb69dc…` matched the prior digest `sha256:54a20333…` at C1 63.19 vs 63.84, C2 116.53 vs 114.67, C5 227.15 vs 218.44, and C10 309.72 vs 301.60 tg t/s (all inside the 5% tolerance), with identical quality axes (bfcl 0.0, contract 1.0, hard 0.5, house 0.5, needle 1.0; base weights, so this is a floor, not a chat claim), OOM clean, and ttr 12.09 s. Each cell aggregates two legs per side. This was the earlier local-conversion artifact, not the pinned public mirror (`mradermacher/LFM3-1.7B-Base-GGUF@d38a4ad4…`), which needs the 2026-12-22 confirming second boot. The recipe serves `parallel: 10` at `ctx_size: 32768`, so C2–C10 are batching cells; the 2026-11-07 `parallel: 1` reading was stale. Compare the 2026-12-13 run only with its ABBA baseline, not the 2026-11-07 uninstrumented cell.

**Repin measured 2026-12-13; instrumented, all four ABBA legs healthy.** The `upstream-b80ec40` tag re-resolved after the 2026-12-08 rebuild, from `sha256:54a20333…` to `sha256:c6eddf71…`, so this arm was retested old digest against new, two legs per side, one Spark. At concurrency 1 the pair is 143.27 vs 143.19 tg t/s (0.05% delta, well inside the 5% tolerance), both legs OOM clean, with identical quality axes (bfcl 1.0, contract 1.0, hard 1.0, house 0.5, needle 1.0; the same two house misses on both sides). The recipe remains `parallel: 1`, so the root index's C2–C10 stay `—`: the retest's `c > 1` cells are 10-slot aggregates from the staged recipe on the separate `sha256:e0eb69dc…` digest, a different image resolution that does not fill this row. The 2026-11-07 ladder and house 93 remain the arm's measurement of record.

**Pin moved 2026-12-10.** The `upstream-b80ec40-20261209` build (`sha256:e0eb69dc7fcd…`) replaced `upstream-b80ec40-20261208` (`sha256:54a20333…`), same `LiquidAI/d1-2B-Q8_0` revision `4a181094`. Two instrumented ABBA digest pairs, four healthy legs each, OOM `clean`, 5% tolerance, on single-request smoke cells (1 request per leg at C1, 2 per leg at C4): the paired run measured **46.46 vs 40.52 req/s at C1 (+14.7%)** and **54.21 vs 51.18 req/s at C4 (+5.9%)**, 12.2 s TTR; the earlier pair reproduced the direction (43.01 req/s C1, 53.56 C4, 13.1 s TTR). Those cells are instrumented smoke and are not the ladder, so the d1-2B ladder table above stays the 2026-11-07 pre-instrumentation run on the earlier build — a floor for the new digest, never substituted into the row — and accuracy stays `—` for the same reason as before.

**Pin moved 2026-12-12 (d1-2B recipe).** The `upstream-b80ec40-20261210` build (`sha256:c6eddf71…`) replaced `upstream-b80ec40-20261209` (`sha256:e0eb69dc…`). The instrumented ABBA digest pair (`rcpt-ba061f96a151` baseline vs `rcpt-3da6a785e1c2` candidate) ran four healthy legs on one DGX Spark with OOM `clean` and 5% tolerance, measured on the shared llama.cpp container's chat ladder (the d1-2B surface is prefill-only and carries no decode ladder of its own): c1 **64.78 vs 65.60 t/s** (+1.3%), c2 **122.13 vs 120.15 t/s** (−1.6%), c5 **161.76 vs 157.01 t/s** (−2.9%), c10 **175.47 vs 171.94 t/s** (−2.0%), prefill flat at ~4.1k t/s, TTR **12.1 s**. Every cell sits inside the 5% tolerance, so this is a re-pin only: no new row, and the d1-2B ladder table above stays the 2026-11-07 pre-instrumentation run on the earlier build — a floor for the new digest, never substituted into the table.

**Pin moved 2026-12-12 (Omni recipe).** The `upstream-b80ec40-20261210` build (`sha256:c6eddf71…`) replaced `upstream-b80ec40-20261208` (`sha256:54a20333…`), same `LiquidAI/d1-Omni-2B-GGUF` revision `36707287…`. One instrumented ABBA digest pair (`rcpt-dce570310900` baseline vs `rcpt-ebb6af895eed` candidate) ran four healthy legs on one DGX Spark, OOM `clean`, 5% tolerance, on smoke cells (1 request per leg at C1, 4 per leg at C4): C1 **36.71 → 39.13 req/s (+6.6%)**, C4 **51.55 → 50.93 req/s (−1.2%)**, aggregate **+2.0%**, TTR **13.3 s**; a solo C1/C4 run measured **43.72/52.51 req/s** at 12.1 s TTR. These are smoke cells, not the lane's C1/C2/C5/C10 100-request ladder, so the row's ladder cells stay `—`. The digest move is performance-equivalent on the text path; the arm's only differentiator, the audio `input_audio` path, is still unmeasured on `sha256:c6eddf71…` — the 2026-11-07 probe failed on the previous digest (WAV tokenized as text, 364,286 tokens, HTTP 500) — so `tools/omni-audio-probe.py` must run against this ref before ship or retire. The item's license status is unresolved; the row carries 📜 to match the gated d1-2B sibling until confirmed.

**LFM3-1.7B Q4_K_M fleet-smoke engine digest re-resolution (2026-12-13).** Before consolidation, the `upstream-b80ec40` tag resolved to a newer digest (`sha256:54a20333…` → `sha256:e0eb69dc…`) with the same upstream build and model revision (`cd0c74c5…`), so this is an engine digest re-pin, not a new arm. The two builds now live in `ghcr.io/littlecedar/littlecedar-llamacpp` as `upstream-b80ec40-20261208` (`54a20333…`) and `upstream-b80ec40-20261209` (`e0eb69dc…`). The `zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp` recipe is the standing boot vehicle and mirrors the shipped `liquidai-lfm3-1.7b-q4km-llamacpp` arm's launch shape; that row's cells are unchanged. ABBA pair on one node (a1/b1/b2/a2, two legs per side, 10 samples per rung, d0 pp2048/tg128): the candidate measured C1 **137.72** / C2 **271.63** / C5 **415.50** / C10 **421.81** t/s against the baseline's 140.07 / 255.99 / 413.23 / 424.92 — C1 −1.7 %, C5 +0.5 % and C10 −0.7 % inside the 5 % band, C2 +6.1 % outside it but favorable — and identical quality on the paired instrument (contract 2/2, BFCL 2/2, hard 2/2, needle 2/2 at 2,048 and 8,192, house 2/4 with the same `house_easy_capital` miss and `house_hard_reverse` truncation on both sides), both boots healthy and `oom_verdict: clean`. Candidate TTR **12.3 s** (baseline TTR not captured). Receipts `rcpt-f5a5f9b1d000` (baseline) and `rcpt-862a1615687c` (paired candidate).

## Declined updates

### Update finding `4ec0b557fdb3` — `superiilab/Sii-LFM3-1.7B-Peymandc-Heretic-Q4_K_M` (declined 2026-12-22)

The `D:newer-quantisation` finding proposes swapping the pinned model on
`liquidai-lfm3-1.7b-q4km-llamacpp.yaml` for
`superiilab/Sii-LFM3-1.7B-Peymandc-Heretic-Q4_K_M`. It is **not adopted** — the candidate is a
Super ii signed `.siic` capsule distribution, not a GGUF quantisation:

| item | evidence |
|---|---|
| checkpoint format | siblings are only `.gitattributes`, `LFM3-1.7B-Peymandc-Heretic-Q4_K_M.siic`, `LICENSE`, `README.md` and `assets/capsule-banner.png`; no `.gguf` blob exists for `llama-server -hf {model}` to download. The card requires Sii Unfold v0.5.1 on macOS Apple Silicon to restore the weights. |
| provenance | `Peymandc/LFM3-1.7B-Heretic-Uncensored-GGUF@492a6ce317cdc225aef9613fa248028238e31286`, a third-party abliterated/uncensored derivative (card tags `heretic`/`uncensored`/`abliterated`/`decensored`, and it already declares `new_version` `Peymandc/LFM3-1.7B-Uncensored-Peymandc-V2-GGUF`), not a newer quantisation of the vendor weights. |
| revision pin | observed HF head sha `6e0f69fe350ea2a36061b1b7f7abdad4de3bdcc3` (re-fetched 2026-12-22; lastModified 2026-12-22T11:53:15Z, createdAt 2026-12-22T11:52:38Z, usedStorage 27.3 MB). |
| license | `other` / LFM Open License v1.0 — the same class already shipped by this lane, not a blocker. |

`recipes/liquidai/liquidai-lfm3-1.7b-q4km-llamacpp.yaml` is unchanged and still pins
`LiquidAI/LFM3-1.7B-GGUF:Q4_K_M@cd0c74c575b5c416f3011b5b4c298077f26ca8c2` with container
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261210@sha256:c6eddf71bac2a4f668c249d8a47fa4b490f84e5010dd079aa91ac0ad38147e71`.
An archival tombstone at
[`attic/liquidai/zz-declined-superiilab-sii-lfm3-1.7b-peymandc-heretic-q4km.yaml`](../../attic/liquidai/zz-declined-superiilab-sii-lfm3-1.7b-peymandc-heretic-q4km.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.
