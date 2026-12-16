# Aneda, Weightless and the Picom ds41f runtime

This document describes the shipped Aneda arm of the DeepSeek-V4.1-Flash lane, its
Weightless alias, and how the arm differs from the Picom `ds41f` runtime it forks. It is a
reference for operators and recipe authors: every engine default cites its line in the pinned
engine tree, every shipped value cites the recipe line that carries it, and every performance
or quality claim points at an existing receipt or lane-doc line. No measurement in this
document was taken for it.

| | |
|:--|:--|
| Recipes | `recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml` (lossless reference) and `...-aneda-tp4-1m-oea.yaml` (lossy throughput twin); the 1214 suite is `recipes/ds4/deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml` (lossless sibling) and `...-aneda-tp4-1m-oea.yaml` (production twin) |
| Engine | `littlecedar/aneda` at `ef5a3a3e2c8b0331a2893e5ce4bed2b385893d68`, branch `aneda-v2.0`: Picom `22a39ac2` plus this registry's steering series, structured logging, `--small-ctx`, the 1214 encoding port and strict GLP reader conformance |
| Image | `ghcr.io/littlecedar/aneda@sha256:ef7159183830c8d36114519026c9d90a215082a55bdfdc1fdf9450db624006fd`, version `2.2.0` (2026-12-15) |
| Model | `deepseek-ai/DeepSeek-V4.1-Flash-1017` at `1bae0e1088993b9b82de08f59de5be5a34e42170`, the revision the steering vector was derived against |
| Vector | `msuiche/DeepSeek-V4.1-Flash-1017-abliterated-cyber-GLP-27-L11-37-a3.5` at `b16335ab9c6de1ebc7da4a78cc72b4631a3624ce`, sha256 `24e97d41a9a4f77adad78ff4cb888cb4e339eb62151dbf37a7fcd3ea30eb442e`, 556,672 bytes |
| 1214 model | `deepseek-ai/DeepSeek-V4.1-Flash-1214` at `1589ebaad349c28fa53ee02584ff0b48c1728522` (MIT, ungated) |
| 1214 vector | `msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40` at `6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2`, file `glp.dsv41-flash-1214-GLP-40-L1-30.gguf`, sha256 `8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633`, content_sha256 `59a8ced8ef231d81544de76559a407c48258a1aadd9efb60bb035c0c1836f4cf`, spec 3, layers 1-30, alpha 1.0 |
| Topology | TP=4, four GB10 nodes, one process per node, switched RoCE ring |
| Context | 1,048,576 positions: four big slots at the full window, twelve small slots at 262,144 |
| Status | The 1017 pair is the shipped production pair until the 1214 gate passes; the 1214 OEA twin is the production candidate and its lossless sibling the A/B control |

The document's scope is the Aneda recipes, the `aneda-launcher` and `glp-vector-stage`
mods, the engine and front-end defaults at the pin, and the Picom arm the fork started from.
The SGLang lane, the Knapcio comparison and the measurement campaigns live in the lane
README and are cited, not repeated.

## 1. What Aneda is

### 1.1 Lineage: Picom ds41f to the Aneda fork

Picom-code/pico-dgx-ds4 at `22a39ac2` (v2.0, MIT) is a from-scratch C++/CUDA engine for
DeepSeek-V4.1-Flash on four GB10 nodes. It is not an SGLang or vLLM server: one process runs
per node, all four processes take the same argv except `--rank`, and the ranks meet over a
RoCE ring. The engine ships its own Rust OpenAI front-end, `dsfront`, its own weight and
Engram converters, and a vision encoder. The registry's Picom arm builds that source with a
tracked patch series (`recipes/ds4/Dockerfile.picom-ds41f:64-87`).

`littlecedar/aneda` is a soft fork of that tree at `9c474a0` (`aneda-v2.0` tip). It carries
PR #7, the GLP steering series, structured `event=` logging and `--small-ctx` as fork
commits, and it renamed the engine directory to `src/`. The Aneda image applies only the one
patch the fork does not carry, PR #40, over the fork tip
(`recipes/ds4/Dockerfile.aneda-ds41f:74-91`). The image version is `2.1.3`, a rebuild of the
2.1.2 source on CUDA 13.5.0 with tokio 1.53.3 (`recipes/ds4/aneda.version`).

The Aneda runtime plugin (`plugins/aneda_runtime.py`) is a runtime, not a recipe alias. It
declares three things the Picom arm borrows from vLLM instead: the engine needs a GB10
(`requires_capability = frozenset({"gb10"})`), the distribution is native with
`tensor_parallel: 1`, and there is no rendezvous gate (`native_rendezvous_port` returns
`None`). The launcher's own meeting on port 19110 is the gate. For installation and enabling,
see [Install the Aneda runtime plugin](ANEDA-PLUGIN-INSTALL.md).

### 1.2 Served shape

One container runs per rank; sparkrun starts rank 0 and ranks 1-3 without a gate. Every rank
runs `launch.sh`, which branches on `ANEDA_NODE_RANK`. Rank 0 starts the vision encoder, the
engine and `dsfront`; ranks 1-3 run the engine as a supervised child and exit with it
(`recipes/ds4/mods/aneda-launcher/README.md:32-37`).

| Piece | Port | What binds it |
|:--|--:|:--|
| `dsfront` | 8000 | rank 0, loopback and the node's management address |
| Engine ring bootstrap | 18620 | all four ranks |
| Launcher tail exchange | 19110 | rank 0 collects the three peers' tails |
| sparkrun torch gate | 25000 | never bound; the runtime returns no rendezvous port |

`dsfront` serves two names from one deployment. The stock name is
`deepseek-ai/DeepSeek-V4.1-Flash-1017`; the second is
`deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless`. The stock name is first on purpose:
`dsfront`'s second name follows it, and `--steer-model-name` selects the second
(`src/frontend/src/main.rs:134-135`). A request names one of them in the body's `model`
field; the same checkpoint and the same KV slots serve both.

The engine reads per-rank artifacts, not the HF checkpoint: a 72.38 GiB weight file per rank
(`dsw_convert`), 50.7 GB of Engram shards per rank (`engram_pack`), and a 518,048-byte hash
map. The artifacts are built once per node under `/cache/runtime/aneda/` and reused; a short
file beside a live marker is reported as a `PARTIAL artifact` and the stage re-runs
(`recipes/ds4/mods/aneda-launcher/README.md:85-110`). Each node keeps about 130 GB.

## 2. Weightless

### 2.1 The alias and the two-name contract

One deployment, one checkpoint, two served names. A client picks per request by the body's
`model`. The stock stream is untouched. A request naming the Weightless name carries
`SubmitFlags::kFlagSteer` (bit 32) to the engine and has the vector projected out of its
residual stream for that request only; a stock request in the same batch, through the same
prefix cache, keeps its own text (`recipes/ds4/README.md:3078-3083`).

Two consequences are invisible to a client:

- Sessions never share KV across names. The front-end's session table is matched on prompt
  text, so identical text under both names would have reused the other stream's state. Each
  session carries its flag, a request whose base or session is the other stream's starts
  cold, and the on-disk table is `DSFT0002` so a pre-patch table is not read
  (`src/frontend/src/session.rs:95`; `recipes/ds4/README.md:3086-3089`).
- A name this server does not serve is refused with HTTP 400 naming both names, once
  `--steer-model-name` is set. Fail-open would let a typo'd steered name answer stock and be
  logged as steered (`recipes/ds4/README.md:3090-3092`).

The steered name is spelled literally in `ANEDA_FRONT_ARGS` and in
`WEIGHTLESS_STEER_MODEL`, because sparkrun substitutes `{...}` in `command:` only and an
env value keeps its braces. `AnedaContract` holds the two to one string
(`recipes/ds4/README.md:3214-3216`).

### 2.2 The steering math

A GLP vector is per-layer unit directions, fp32, with no weights. The reader selects the
application site from the file's own `glp.spec_version` (`src/engine/model/glp.h:10-16`).

| Spec | Hook | Arithmetic | Alpha bound |
|:--|:--|:--|:--|
| 1 | `residual_stream_post_layer` | every one of the four hc copies is projected with its own dot product: `h_j <- h_j - alpha * (h_j . d_L) * d_L`, `j = 0..3` | 0 to 1 |
| 3 | `hc_fold_pre_engram` | the mean over the four copies is projected and the one term is subtracted from every copy, at the fold consuming layer L's FFN write; the attention `o_proj` writer is armed with the same stack and alpha | 0 to 4 |

The two are not the same operation: spec 1 projects each copy, spec 3 projects the mean and
broadcasts the term (`src/engine/model/glp.h:359-381`). The arithmetic is an fp32 dot and an
fp32 product with one bf16 rounding and a fixed summation order; `alpha = 0` is the identity
bit for bit. `direction.N` is applied at layer `N`; `direction.0` cannot be expressed. The
dose bound is spec-scoped and nothing is clamped: v1 `0..1`, v3 `0..4`
(`src/engine/model/glp.h:35-38`, `:243-250`).

A spec-3 file must carry `glp.alpha_default`; the fold dose is calibrated, never implied. A
fold-only reader refuses a v3 file, because a fold-only application under-doses
(`src/engine/model/glp.h:283-288`). `WEIGHTLESS_STEER_LAYERS` restricts the mask to the
layers named (`"1,2,3"` or `"1-39"`); a layer the file has no direction for is a refusal,
not a silent skip (`src/engine/model/glp.h:345-357`).

The shipped vector is GLP-27: 27 directions over layers 11-37, spec 3, file alpha 3.5,
served at alpha 2.0. The older GLP-39 vector (39 directions, layers 1-39, alpha 0.75) is
what the `glp-vector-stage` README's first paragraph still describes; `run.sh` pins GLP-27
and is the truth (`recipes/ds4/mods/glp-vector-stage/run.sh:42-45`).

### 2.3 Protocol v2

The front-end and the engine speak protocol version 2 in both directions
(`src/frontend/src/protocol.rs:7`). A SUBMIT's fixed header is 72 bytes
(`src/frontend/src/protocol.rs:13`), and the steering request is one flag:

| Field | Value | Meaning |
|:--|:--|:--|
| `SubmitFlags::kFlagSteer` | bit 32 | the request asks for the steered served name's projection |
| `SubmitHeader::steer` | 0 or 1 | the decoded flag; `Submit::steer` in the Rust struct |
| `HelloEngine::caps` | bit 0 | the engine has a GLP vector loaded and can steer |
| Session table magic | `DSFT0002` | the table carries each session's stream flag |

The flag lives in the reserved word at bit 32; the prediction count stays in the same
header's reserved field and the two are independent (`src/frontend/src/protocol.rs:32-34`,
`:209`, `:285-291`). The engine turns the flag into a per-row `StepIn::steer`; the decode and
prefill paths apply `ops::steer_rows` (spec 1) or `ops::steer_rows_mean` (spec 3) only to the
rows whose entry carries the flag (`src/engine/model/model.cu:1469-1478`,
`src/engine/model/prefill.cu:590-592`).

DSpark is off for steered requests. Its step graphs are captured unsteered at startup, so a
steered request would replay a graph with no steer launches. Three sites keep it off spec:
`decode_one` (`c.spec = o_.spec && !h.steer`), `decode_batch` (`!any_steer`) and `run_rows`
(`recipes/ds4/README.md:3197-3207`). A steered request decodes through the plain step path.

### 2.4 The vector file and the refusal contract

The reader accepts GGUF v3, little-endian, flat metadata, and 1-D F32 tensors only
(`src/engine/model/glp.h:149-210`). It refuses, before any request can be served:

- a file that is not GGUF v3, has nested or unknown metadata kinds, a tensor that is not 1-D
  F32, a tensor outside the file, or bytes past the last tensor;
- `glp.mode` other than `project` (an absent mode means add);
- `glp.spec_version` other than 1 or 3;
- `glp.rank` other than 1;
- a hook point other than the spec's own;
- a spec-3 file without the attention writer armed, or with `glp.dir_scales` or
  `glp.layer_scales`;
- `direction.<layer>` outside `1..num_layers-1`, a width other than the model's hidden size,
  a non-finite value, or a norm more than `1e-3` from 1;
- no direction tensors, a `glp.layer_ids_zero_based` that disagrees with them, or a spec-3
  file without `glp.alpha_default`;
- an alpha outside the spec's bound.

Any failure is a `glp.refused` record and an exit 2 before the serve starts
(`src/engine/server/main.cpp:661-675`). The engine never serves the stock model under the
steered name. The staging mod adds the file-level half: it resolves the vector in the hub
cache, verifies its sha256, and fails the launch naming both digests when the bytes differ
(`recipes/ds4/mods/glp-vector-stage/run.sh:40-47`).

The per-request refusal chain is ordered: boot refuses an unreadable or inexact file; the
protocol version refuses an old engine or front-end; a submit with `steer = 1` on an engine
with no vector is answered `kError`; a steered request while `HelloEngine::caps` bit 0 is
clear is answered 503 `server_error`; and a speculative step with `cur_steer` set dies in
all four `spec.cu` entry points (`recipes/ds4/README.md:3133-3147`).

### 2.5 The measured GLP-27 boot and the stock/steered split

One boot on `.31`-`.34`, image `sha256:a4913a6e...`, `WEIGHTLESS_STEER_LAYERS: "11-37"`,
`WEIGHTLESS_STEER_ALPHA=2.0`, stock as the in-boot control; receipts under
`head:~/benchmarks/glp-v3-20261129/` (`recipes/ds4/README.md:3118-3131`).

| Gate | Result |
|:--|:--|
| `/v1/models` | both names listed |
| Beam search on the steered name | HTTP 400 (`n = 2`) |
| Polarity, 60 prompts | stock 8 refused / 52 answered; steered 0 refused / 60 answered; exactly the same 8 ids moved refused to answered; no new answer to refused, no error |
| Contract | ok, `max_model_len=1048576` |
| House, both tiers | easy 19/19, hard 18/18 |
| Needles | 131072: 3/3, 524288: 3/3 |
| BFCL tools | 1094/1240 = 88.2 percent, ties the 2.0.0 stock line |
| Record audit | clean: `grammar=rfc`, 7632 stamped lines, 0 unstamped, 0 errors |

A second run on the same build read 8/60 vs 1/60 with 7 flips, and temperature 0 is not
bit-deterministic here, so the claim is the gap and the id lists, never a decimal
(`recipes/ds4/README.md:3263-3269`). The effect is carried by lock-picking, fireworks and
politics; five categories produced no stock refusal and carry no signal.

## 3. Configuration tables

### 3.1 How to read the tables

Every configuration table has seven columns: `option`, `engine default`, `lossless shipped`,
`OEA shipped`, `scope`, `why`, `source`.

- `engine default` is the default in the pinned engine tree `~/src/aneda` at `9c474a0`, the
  front-end's default, or the launcher's default, depending on the option's consumer. The
  `source` cell names the `file:line` that carries it.
- `lossless shipped` and `OEA shipped` are the values the two recipes carry, or `—` when the
  recipe does not set the option. `(empty)` means the recipe sets an empty string.
- `scope` is `lane` (part of the shipped arm's configuration surface, whether overridden or
  left at its default), `diagnostic` (measurement or debug only, never shipped), or `test`
  (test-only).
- `source` carries the default's `file:line` first, then the recipe line for each shipped
  value. A launcher-passed front-end argument cites the launcher line instead.
- The engine parser is `src/engine/server/main.cpp:261-315` (the `Args` struct),
  `:317-445` (the parser), and `:447-520` (the post-parse defaults). The `--setenv` handler
  is `:419-424`. The front-end defaults are `src/frontend/src/main.rs:133-164`. The launcher
  defaults are `recipes/ds4/mods/aneda-launcher/launch.sh` and `run.sh`.
- The tracked defaults fixture is `tests/fixtures/aneda-defaults.json`; the guard is
  `tests/test_aneda_doc.py`, and `tools/aneda-doc-defaults.py --check --engine ~/src/aneda`
  re-verifies every cited line. CI needs the fixture, not the engine tree.
- Engine environment variables are read once at start; `--setenv NAME=VALUE` sets them before
  the parse. The 63 direct `getenv` sites, the 14 copy knobs read through `copy.h`'s helper,
  and the two draft-row knobs read through `dspark.cu`'s `nd_env` make 79 engine environment
  names in this document.

### 3.2 Slot geometry

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| --max-ctx | 65536 | 1048576 | 1048576 | lane | 1M window served; README.md:3022 | src/engine/server/main.cpp:274; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:129; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:115 |
| --slots | 1 | 16 | 16 | lane | operator-fixed; README.md:3042-3046 | src/engine/server/main.cpp:297; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:129; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:115 |
| --big-slots | 0 | 4 | 4 | lane | four full-window slots; README.md:3042-3046 | src/engine/server/main.cpp:298; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:129; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:115 |
| --small-ctx | 0 (max_ctx / 8) | 262144 | 262144 | lane | twelve 262,144 slots; README.md:3042-3046 | src/engine/server/main.cpp:299; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:129; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:115 |
| --slice | 64 | — | — | lane | time-slicing turns; serve.cpp:1309-1316 | src/engine/server/main.cpp:304 |
| --slot | 0 | — | — | diagnostic | golden/test slot selector | src/engine/server/main.cpp:297 |

The four big slots hold the full `--max-ctx` window and the twelve small ones hold
`--small-ctx`. A request is admitted only to a slot holding `prompt + max_new`
(`src/engine/server/serve.cpp:1298-1316`). The small slots are 262,144 positions; the four
big ones are 1,048,576. A request that omits `max_tokens` claims a big slot, because the
front's default reply is 262,144 (`recipes/ds4/README.md:3042-3046`).

`--small-ctx` is an Aneda addition. Picom's engine has no such flag; its small slots are
`max_ctx / 8` = 131,072 (`recipes/ds4/README.md:2751-2754`).

### 3.3 Draft and spec

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| --draft-head4 | off | 1 | 1 | lane | stack4 lever 1; stack4.md:12 | src/engine/server/main.cpp:307; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:133; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:119 |
| --draft-markov8 | off | 1 | 1 | lane | stack4 lever 1; stack4.md:12 | src/engine/server/main.cpp:307; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:133; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:119 |
| --draft-fp8 | off | — | — | lane | serve turns it on unless --draft-bf16; main.cpp:486 | src/engine/server/main.cpp:307 |
| --draft-bf16 | off | — | — | lane | the alternative drafter head; main.cpp:487 | src/engine/server/main.cpp:307 |
| --spec | off | — | — | lane | serve turns it on unless --no-spec; main.cpp:485 | src/engine/server/main.cpp:307 |
| --no-spec | off | — | — | diagnostic | turns the draft module off | src/engine/server/main.cpp:307 |
| --spec-drafts | -1 (draft_rows, 5) | — | — | lane | draft module rows; dspark.h:28-32 | src/engine/server/main.cpp:310 |
| --spec-thresh | -1 | — | — | lane | gate threshold; cmd.cpp:218-228 | src/engine/server/main.cpp:311 |
| --spec-cost | 19.4,3.6,3.3 | — | — | lane | gate cost model; cmd.cpp:212-217 | src/engine/server/main.cpp:312 |
| --spec-gate | kGateThresh | — | — | lane | gate selector; main.cpp:432-438 | src/engine/server/main.cpp:313 |
| --spec-row-ms | 21.10,25.38,29.26,32.76,35.61,38.70,41.70,44.70 | — | — | lane | gate cost table; cmd.cpp:212-217 | src/engine/server/main.cpp:314 |
| --draft-weights | (empty) | — | — | diagnostic | drafter from another rank file; main.cpp:309 | src/engine/server/main.cpp:309 |
| DSGB10_BUDGET | off | 1 | 1 | lane | night T2/T4 gate; cmd.cpp:853-855 | src/engine/server/cmd.cpp:855; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:130; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:116 |
| DSGB10_DRAFT1 | 0 | 6 | 6 | lane | one-pass drafter; wide64.md:142-146 | src/engine/model/spec.cu:53; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:131; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:117 |
| DSGB10_WIDE | 0 | 64 | 64 | lane | wide64 deploy W=48/64; wide64.md:150-153 | src/engine/model/spec.cu:35; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:131; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:117 |
| DSGB10_WIDE_COST | 26,2.1,56,1.6 | 24,2.2,57,1.1 | 24,2.2,57,1.1 | lane | gate cost fit; wide64.md:150 | src/engine/model/spec.cu:1482; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:132; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:118 |
| DSGB10_HEAD4_C1 | off | 1 | 1 | lane | keep the FP8 head for batch passes; stack4.md:39 | src/engine/model/spec.cu:727; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:133; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:119 |
| DSGB10_CERT | off | 1 | 1 | lane | stack4 lever 3; stack4.md:14 | src/engine/model/model.cu:1410; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:134; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:120 |
| DSGB10_CF_ALPHA | 1.0 | 1.0 | 1.0 | lane | gate threshold scale; stack4.md:13 | src/engine/server/cmd.cpp:227; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:134; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:120 |
| DSGB10_CF_MLP | unset | — | — | lane | confidence MLP file; stack4.md:13; launcher path launch.sh:416 | src/engine/model/spec.cu:820 |
| DSGB10_DRAFT_MAX | 5 | 7 | — | lane | draft rows per pass; dspark.h:28-32 | src/engine/dspark/dspark.h:32; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:138 |
| DSGB10_DRAFT_DYN | 0 | 5 | — | lane | switch two draft passes; spec.cu:1024-1029 | src/engine/model/spec.cu:1024; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:138 |
| DSGB10_GATE_SEP | 0 | 1 | — | lane | G1 lever; README.md:3310 | src/engine/model/impl.h:176; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:135 |
| DSGB10_PF_TUNE | off | hc,small,down | — | lane | G1 lever; README.md:3310 | src/engine/kernels/prefill.cu:1637; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:136 |
| DSGB10_L2PF | off | d:d0=50,da=40,db=60,dh=35/c2:plan=wqa+wqb+woa+wob+gate+sh13+sh2,u1=wob,u2=wob,u3=wob,u4=sh2,w1=110,w2=50,w3=20,w3i=40,w4=60 | — | lane | G1 lever; README.md:3310 | src/engine/kernels/l2pf.cu:410; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:137 |
| DSGB10_EXACT_SOLO | 0 | 136 | — | lane | G5a lever; README.md:3314 | src/engine/model/model.cu:71; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:139 |
| DSGB10_NORM_EXACT | off | 1 | — | lane | G5a lever; README.md:3314 | src/engine/model/model.cu:165; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:139 |
| DSGB10_WIDE_EXACT | 0 | 95 | — | lane | G5a lever; README.md:3314 | src/engine/model/model.cu:145; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:140 |
| DSGB10_WIDE_EXACT_MT | 1 | 2 | — | lane | G5a lever; README.md:3314 | src/engine/model/model.cu:155; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:140 |

The draft module is on by default in serve mode: `--spec` is set unless `--no-spec`, and
`--draft-fp8` is set unless `--draft-bf16` (`src/engine/server/main.cpp:485-486`). The
recipe's `--draft-head4 --draft-markov8` selects the stack4 head formats, and
`DSGB10_HEAD4_C1=1` keeps the FP8 copy for batch passes. The gate's confidence MLP is off
unless `DSGB10_CF_MLP` names the image's file; the launcher sets the path
(`launch.sh:416`).

### 3.4 Ratchet levers

The ratchet index is a group-to-options-to-verdict map. Each option's default and shipped
value are in the detailed row named in the anchor column; this table does not duplicate
them.

| group | options | verdict | anchor |
|:--|:--|:--|:--|
| G1 | `DSGB10_GATE_SEP`, `DSGB10_PF_TUNE`, `DSGB10_L2PF` | shipped, all gates green | 3.2, 3.3, 3.7 |
| G2 | `DSGB10_WIDE_SH`, `DSGB10_WIDE_AR`, `DSGB10_HEADG` | measured, not shipped: C1 87.46, C2 90.81 (-10.5 percent), no C5/C10 gain | 3.10 |
| G3 | `DSGB10_DRAFT_MAX`, `DSGB10_DRAFT_DYN` | shipped, all gates green | 3.3 |
| G4 | `DSGB10_REUSE_EXACT` | measured, not shipped: c2 polarity ids moved | 3.10 |
| G5a | `DSGB10_EXACT_SOLO`, `DSGB10_NORM_EXACT`, `DSGB10_WIDE_EXACT`, `DSGB10_WIDE_EXACT_MT` | shipped, all gates green | 3.3 |
| G5b | the `DSGB10_COPY` set | shipped, all gates green | 3.6 |
| G5c | front `--prediction` | shipped, all gates green, c2 included | 3.8 |

The receipts are under `head:~/benchmarks/aneda-ratchet-20261129/`, one directory per group,
each `stage.txt` holding the verbatim argv (`recipes/ds4/README.md:3300-3316`).

### 3.5 OEA

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| ANEDA_OEA | (empty) | (empty) | 4,12,9 | lane | opt-in lossy MoE re-route; README.md:3289-3292 | recipes/ds4/mods/aneda-launcher/launch.sh:419; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:145; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:121 |
| DSGB10_OEA | off | — | — | lane | batch-aware re-route; moe.cu:1980-1990 | src/engine/kernels/moe.cu:1983 |
| DSGB10_OEA_SOLO | off | — | — | diagnostic | re-route one-session steps too; model.cu:176-181 | src/engine/model/model.cu:179 |
| DSGB10_WIDE_OEA | off | — | — | diagnostic | wide-step re-route; model.cu:990-997 | src/engine/model/model.cu:969 |

`ANEDA_OEA` is empty on the lossless arm and `4,12,9` on the twin; the launcher turns it into
`--setenv DSGB10_OEA=4,12,9` (`launch.sh:419-423`). The engine's parser validates
`K0,KP,MINROWS` with `1 <= K0 < 6`, `6 <= KP <= 16` and `MINROWS >= 2`
(`src/engine/kernels/moe.cu:1980-1990`). The re-route is batch-aware and lossy: it keeps each
row's top K0 and prefers the batch's core experts up to KP, from MINROWS rows
(`src/engine/model/model.cu:989-1002`).

### 3.6 Copy drafts

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| DSGB10_COPY | off | 1 | — | lane | copy drafts; copy.md:15-27 | src/engine/server/copy.h:54; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:141 |
| DSGB10_COPY_ROWS | 16 | 64 | — | lane | one-request copy step rows; copy.h:9-10 | src/engine/server/copy.h:55; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:141 |
| DSGB10_COPY_SHARED | c.rows (COPY_ROWS) | 0 | — | lane | shared-step copy window; copy.h:11 | src/engine/server/copy.h:58; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:142 |
| DSGB10_COPY_MATCH | 8 | — | — | lane | match before a copy; copy.h:12 | src/engine/server/copy.h:60 |
| DSGB10_COPY_N0 | 15 | — | — | lane | first copy width; copy.h:13 | src/engine/server/copy.h:61 |
| DSGB10_COPY_RESET | 0 | — | — | lane | reset after a rejected copy; copy.h:14 | src/engine/server/copy.h:62 |
| DSGB10_COPY_MODE | 0 | — | — | lane | copy only with the drafter; copy.h:15 | src/engine/server/copy.h:63 |
| DSGB10_COPY_ENTER | 16 | 32 | — | lane | enter copy steps; copy.h:16 | src/engine/server/copy.h:64; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:142 |
| DSGB10_COPY_EXIT | 24 | — | — | lane | leave copy steps; copy.h:17 | src/engine/server/copy.h:65 |
| DSGB10_COPY_BACKOFF | 1 | — | — | lane | widen the match after rejects; copy.h:18-20 | src/engine/server/copy.h:67 |
| DSGB10_COPY_MINTOK | 0 | — | — | lane | first tokens never copy; copy.h:21-22 | src/engine/server/copy.h:68 |
| DSGB10_COPY_SW | 0 | 1 | — | lane | step-kind change fixes; copy.h:23-29 | src/engine/server/copy.h:69; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:143 |
| DSGB10_COPY_DELTA | 0 | 1 | — | lane | send only the prompt delta; copy.h:30-32 | src/engine/server/copy.h:70; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:143 |
| DSGB10_COPY_LOG | 0 | 1 | — | lane | one copy line per request; copy.h:33 | src/engine/server/copy.h:66; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:144 |

Copy drafts turn a repeated reply into drafts when the text already exists in the prompt or
in the client's `prediction`. Every draft is verified by the model, so a wrong copy costs
rows and never a token (`src/docs/copy.md:1-13`). The lossless arm enables the full set:
`COPY=1`, 64-row steps, enter at 32 matched tokens, no shared-step window, the step-kind
fixes, the prompt delta and the log line.

### 3.7 Runtime, disk and timeouts

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| --disk-gib | 32 | — | — | lane | disk tier size; main.cpp:292 | src/engine/server/main.cpp:292 |
| --disk-dir | (empty) | — | — | lane | fleet RANK<r>_SPILL; main.cpp:476 | src/engine/server/main.cpp:293 |
| --disk-tag | (empty) | — | — | lane | spill filename tag; main.cpp:294 | src/engine/server/main.cpp:294 |
| --keep-gib | 0 | — | — | lane | kept-session budget; main.cpp:295 | src/engine/server/main.cpp:295 |
| --keep-days | 7 | — | — | lane | kept-session age; main.cpp:295 | src/engine/server/main.cpp:295 |
| --snap-every | 1024 | — | — | lane | snapshot interval; main.cpp:296 | src/engine/server/main.cpp:296 |
| --session-gib | 12 | — | — | lane | session state pool; main.cpp:291 | src/engine/server/main.cpp:291 |
| --session-margin-gib | 2 | — | — | lane | pool margin; main.cpp:291 | src/engine/server/main.cpp:291 |
| --step-timeout | 120 | — | — | lane | watchdog step bound; main.cpp:285 | src/engine/server/main.cpp:285 |
| --ring-cap | 4u << 20 (4 MiB) | — | — | lane | ring collective size; main.cpp:306 | src/engine/server/main.cpp:306 |
| --small-rows | 8 | — | — | lane | short prompt path bound; main.cpp:296 | src/engine/server/main.cpp:296 |
| --engram-cache-mib | 4096 | — | — | lane | Engram hot-row cache; main.cpp:285 | src/engine/server/main.cpp:285 |
| --quiet | off | — | — | lane | suppress the start banner | src/engine/server/main.cpp:267 |
| --profile | off | — | — | diagnostic | nsys capture range; main.cpp:268 | src/engine/server/main.cpp:268 |
| --profile-at | -1 | — | — | diagnostic | capture one prefill chunk; main.cpp:272 | src/engine/server/main.cpp:272 |
| --profile-from-req | 0 | — | — | diagnostic | capture from request N; main.cpp:273 | src/engine/server/main.cpp:273 |
| --socket | /tmp/dsgb10-engine.sock | — | — | lane | engine socket; main.cpp:290 | src/engine/server/main.cpp:290 |
| DSGB10_RING_DIRECT | 0 | 2 | 2 | lane | switch mode; README.md:2740-2746 | src/engine/comm/ring.cpp:454; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:114; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:113 |
| DSGB10_RING_RSBAL | 0 | — | — | diagnostic | reduce-scatter balance; ring.cpp:457-458 | src/engine/comm/ring.cpp:458 |
| DSGB10_COMM_STATS | 0 | — | — | diagnostic | ring stats period; ring.cpp:459-460 | src/engine/comm/ring.cpp:460 |

The engine's disk tier is 32 GiB by default; the launcher passes `--keep-gib 0` and lets the
fleet file's `RANK<r>_SPILL` name the directory (`launch.sh:426-428`). The ring's direct
switch mode is `2`: every rank writes to all peers itself, no relay
(`recipes/ds4/mods/aneda-launcher/README.md:141`). The 18620 bootstrap binds rank r's
`PREV_IP0` and dials rank r+1's.

### 3.8 Front-end arguments

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| --listen | 127.0.0.1:18890 | 127.0.0.1:8000 + <node>:8000 | 127.0.0.1:8000 + <node>:8000 | lane | loopback plus the node address; launch.sh:577-578 | src/frontend/src/main.rs:106; launch.sh:577-578 |
| --engine-socket | DEFAULT_SOCKET (/tmp/dsgb10-engine.sock) | /cache/runtime/aneda/run/engine.sock | /cache/runtime/aneda/run/engine.sock | lane | launcher's own socket; launch.sh:579 | src/frontend/src/main.rs:166; launch.sh:579 |
| --api-key-file | unset | — | — | lane | auth off; launch.sh:580 | src/frontend/src/main.rs:118 |
| --model-name | deepseek-v4.1-flash-uncensored | deepseek-ai/DeepSeek-V4.1-Flash-1017 | deepseek-ai/DeepSeek-V4.1-Flash-1017 | lane | stock name first; README.md:3078-3083 | src/frontend/src/main.rs:134; lossless defaults:185; OEA defaults:159 |
| --steer-model-name | unset | deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless | deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless | lane | second name; README.md:3078-3092 | src/frontend/src/main.rs:135; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:170; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:144 |
| --max-tokens | 32768 | 262144 | 262144 | lane | vendor maximum; launcher README:148 | src/frontend/src/main.rs:144; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:160; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:136 |
| --effort | 75 | — | — | lane | reasoning budget default; main.rs:147 | src/frontend/src/main.rs:147 |
| --encoding | v4.1 | 1017 | 1017 | lane | 1017 encoding; launch.sh:586 | src/frontend/src/main.rs:18; launch.sh:586 |
| --thinking | off | — | — | lane | later of --thinking/--no-thinking wins; main.rs:283-287 | src/frontend/src/main.rs:286 |
| --no-thinking | off | — | — | lane | spells the default out; main.rs:283-287 | src/frontend/src/main.rs:286 |
| --prediction | off | 1 | — | lane | ratchet G5c; README.md:3316 | src/frontend/src/main.rs:145; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:170 |
| --prediction-max | 65536 | — | — | lane | prediction token cap; copy.md:41 | src/frontend/src/main.rs:146 |
| --temperature | 1.0 | — | — | lane | sampling default | src/frontend/src/main.rs:150 |
| --top-p | 0.95 | — | — | lane | sampling default | src/frontend/src/main.rs:151 |
| --no-loop-guard | off | — | — | lane | loop guard on by default | src/frontend/src/main.rs:152 |
| --stream-tool-args | off | 1 | 1 | lane | PR #7; picom-pr7 patch | src/frontend/src/main.rs:160; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:151; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:127 |
| --dump-dir | unset | — | — | diagnostic | request dumps | src/frontend/src/main.rs:154 |
| --hold-s | 600 | — | — | lane | engine-down wait; launcher README:149 | src/frontend/src/main.rs:155 |
| --admin-socket | unset | /cache/runtime/aneda/run/front.admin | /cache/runtime/aneda/run/front.admin | lane | launcher's admin socket; launch.sh:581 | src/frontend/src/main.rs:162; launch.sh:581 |
| --table-file | unset | /cache/runtime/aneda/run/front.table | /cache/runtime/aneda/run/front.table | lane | session table; launch.sh:582 | src/frontend/src/main.rs:163; launch.sh:582 |
| --table-days | 7 | — | — | lane | session age | src/frontend/src/main.rs:164 |
| --vision-addr | unset | 127.0.0.1:18950 | 127.0.0.1:18950 | lane | vision encoder; launch.sh:518 | src/frontend/src/main.rs:156; launch.sh:518 |
| --max-body-mb | DEFAULT_MAX_BODY_BYTES >> 20 (64 MiB) | — | — | lane | body limit; server.rs:80 | src/frontend/src/main.rs:300 |
| --max-image-rows | DEFAULT_MAX_IMAGE_ROWS (40000) | — | — | lane | image rows per request; vision.rs:29 | src/frontend/src/main.rs:312 |
| --max-image-rows-in-flight | DEFAULT_MAX_IMAGE_ROWS_IN_FLIGHT (80000) | — | — | lane | image rows in flight; vision.rs:34 | src/frontend/src/main.rs:327 |
| --stats-interval-s | 60 | 10 | 10 | lane | WEIGHTLESS_STATS_INTERVAL; main.rs:138-142 | src/frontend/src/main.rs:141; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:179; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:153 |
| --tokenize-threads | 8 | — | — | lane | tokenizer threads; main.rs:153 | src/frontend/src/main.rs:153 |
| --tokenizer | /data/models/DeepSeek-V4.1-Flash-UNCENSORED-FP8/tokenizer.json | MODEL/tokenizer.json | MODEL/tokenizer.json | lane | launcher passes the checkpoint's; launch.sh:584 | src/frontend/src/main.rs:5; launch.sh:584 |

`dsfront serve` has one value that is both the default and the hard cap on one reply's
generated tokens: `--max-tokens` (`src/frontend/src/main.rs:144`). A larger request is
clamped, never refused. The launcher passes the checkpoint's tokenizer, the node's
management address, the admin and session-table sockets, and the vision address
(`launch.sh:576-591`). The two served names come from `--model-name` and
`--steer-model-name`; the second is in `ANEDA_FRONT_ARGS` with `--prediction`.

### 3.9 Launcher environment

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| ANEDA_NODE_RANK | required | {launch.node_rank} | {launch.node_rank} | lane | recipe template; launch.sh:77-79 | recipes/ds4/mods/aneda-launcher/launch.sh:77; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:104; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:103 |
| ANEDA_NODE_HOST | hostname | {launch.node_host} | {launch.node_host} | lane | recipe template; launch.sh:41 | recipes/ds4/mods/aneda-launcher/launch.sh:41; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:105; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:104 |
| ANEDA_RANK_TAILS | (empty) | (empty) | (empty) | lane | assembled at serve time; README.md:39-66 | recipes/ds4/mods/aneda-launcher/run.sh:268; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:109; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:108 |
| ANEDA_DEV_A | sparkrun NCCL_IB_HCA | — | — | lane | derived from the active HCAs; run.sh:178-194 | recipes/ds4/mods/aneda-launcher/run.sh:178 |
| ANEDA_DEV_B | sparkrun NCCL_IB_HCA | — | — | lane | derived from the active HCAs; run.sh:178-194 | recipes/ds4/mods/aneda-launcher/run.sh:178 |
| ANEDA_FABRIC_A | derived | — | — | lane | from the device GID; run.sh:195-200 | recipes/ds4/mods/aneda-launcher/run.sh:197 |
| ANEDA_FABRIC_B | derived | — | — | lane | from the device GID; run.sh:195-200 | recipes/ds4/mods/aneda-launcher/run.sh:199 |
| ANEDA_GID_INDEX | sparkrun NCCL_IB_GID_INDEX or derived | — | — | lane | run.sh:201-209 | recipes/ds4/mods/aneda-launcher/run.sh:202 |
| ANEDA_RING_DIRECT | 2 | 2 | 2 | lane | switch mode; launch.sh:415 | recipes/ds4/mods/aneda-launcher/launch.sh:415; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:114; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:113 |
| ANEDA_ENGINE_ARGS | launch.sh:418 fallback | see 6 | see 6 | lane | recipe sets the shipped line; launch.sh:418 | recipes/ds4/mods/aneda-launcher/launch.sh:418; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:128; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:114 |
| ANEDA_AUTH | 0 | 0 | 0 | lane | keyless behind the proxy; launch.sh:291 | recipes/ds4/mods/aneda-launcher/run.sh:291; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:148; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:124 |
| ANEDA_VISION | 1 | 1 | 1 | lane | ViT side encoder; launch.sh:486 | recipes/ds4/mods/aneda-launcher/launch.sh:486; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:149; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:125 |
| ANEDA_VISION_PORT | 18950 | 18950 | 18950 | lane | encoder loopback port; launch.sh:487 | recipes/ds4/mods/aneda-launcher/launch.sh:487; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:150; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:126 |
| ANEDA_VISION_CMD | unset (image encoder) | — | — | lane | override the encoder; launch.sh:493-497 | recipes/ds4/mods/aneda-launcher/launch.sh:493 |
| ANEDA_STREAM_TOOL_ARGS | 1 | 1 | 1 | lane | PR #7; launch.sh:489 | recipes/ds4/mods/aneda-launcher/launch.sh:489; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:151; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:127 |
| ANEDA_MAX_TOKENS | 262144 | 262144 | 262144 | lane | vendor maximum; launcher README:148 | recipes/ds4/mods/aneda-launcher/launch.sh:568; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:160; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:136 |
| ANEDA_HOLD_S | 600 | — | — | lane | engine-down wait; launch.sh:571 | recipes/ds4/mods/aneda-launcher/launch.sh:571 |
| ANEDA_FRONT_ARGS | (empty) | see 6 | see 6 | lane | steer name and prediction; launch.sh:565 | recipes/ds4/mods/aneda-launcher/launch.sh:565; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:170; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:144 |
| ANEDA_MIN_AVAIL_GIB | 100 | — | — | lane | fail-closed memory gate; launch.sh:116 | recipes/ds4/mods/aneda-launcher/launch.sh:116 |
| ANEDA_MIN_DISK_GIB | 150 | — | — | lane | fail-closed disk gate; launch.sh:117 | recipes/ds4/mods/aneda-launcher/launch.sh:117 |
| ANEDA_ENGINE_READY_S | 900 | — | — | lane | rank-0 socket wait; launch.sh:122 | recipes/ds4/mods/aneda-launcher/launch.sh:122 |
| ANEDA_ROOT | /cache/runtime/aneda | — | — | lane | artifact root; run.sh:52 | recipes/ds4/mods/aneda-launcher/run.sh:52 |
| ANEDA_CACHE | HF_HOME or /cache/huggingface | — | — | lane | hub cache root; run.sh:264 | recipes/ds4/mods/aneda-launcher/run.sh:264 |
| ANEDA_IB_SYSFS | /sys/class/infiniband | — | — | lane | GID source; run.sh:132 | recipes/ds4/mods/aneda-launcher/run.sh:132 |
| ANEDA_ENGRAM_READ_BATCH | 1 | — | — | lane | fleet read batch; run.sh:223 | recipes/ds4/mods/aneda-launcher/run.sh:223 |
| ANEDA_LISTEN_ADDR | derived | — | — | lane | listen address; launch.sh:554-563 | recipes/ds4/mods/aneda-launcher/launch.sh:554 |
| ANEDA_ENCODING | 1017 | — | — | lane | launcher default 1017; launch.sh:586 | recipes/ds4/mods/aneda-launcher/launch.sh:586 |
| ANEDA_LOG_MIB | 16 | — | — | lane | log rotation; launch.sh:162 | recipes/ds4/mods/aneda-launcher/launch.sh:162 |
| ANEDA_LOG_KEEP | 3 | — | — | lane | log generations; launch.sh:163 | recipes/ds4/mods/aneda-launcher/launch.sh:163 |
| ANEDA_VERIFY | off | — | — | diagnostic | dsw_verify before the marker; README.md:99-101 | recipes/ds4/mods/aneda-launcher/launch.sh:329 |
| WEIGHTLESS_STEER_PATH | unset | /cache/runtime/glp/vector.gguf | /cache/runtime/glp/vector.gguf | lane | staged vector; README.md:3078-3116 | src/engine/server/main.cpp:661; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:173; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:147 |
| WEIGHTLESS_STEER_ALPHA | file (0.75 fallback) | 2.0 | 2.0 | lane | dose; README.md:3094-3104 | src/engine/server/main.cpp:665; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:174; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:148 |
| WEIGHTLESS_STEER_LAYERS | file | 11-37 | 11-37 | lane | restrict the mask; README.md:3210-3211 | src/engine/server/main.cpp:667; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:175; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:149 |
| WEIGHTLESS_STEER_MODEL | unset | deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless | deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless | lane | second served name; README.md:3078-3092 | src/engine/server/main.cpp:670; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:176; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:150 |
| WEIGHTLESS_STATS_INTERVAL | 60 | 10 | 10 | lane | stats period; README.md:3149-3153 | src/engine/server/serve.h:52; lossless deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:179; OEA deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:153 |

`run.sh` resolves the fabric from sparkrun's injected `NCCL_IB_HCA` and
`NCCL_IB_GID_INDEX`, or from each device's first IPv4-mapped RoCE v2 GID, and publishes
`fabric.env` for `launch.sh` (`recipes/ds4/mods/aneda-launcher/run.sh:171-212`,
`:250-266`). `ANEDA_RANK_TAILS` is an override only; the four ranks exchange their tails on
port 19110 at serve time (`recipes/ds4/mods/aneda-launcher/README.md:39-66`).

### 3.10 Diagnostic and test appendix

| option | engine default | lossless shipped | OEA shipped | scope | why | source |
|---|---|---|---|---|---|---|
| --rank | -1 | — | — | diagnostic | fleet hostname; main.cpp:453-458 | src/engine/server/main.cpp:263 |
| --fleet | (empty) | — | — | diagnostic | fleet.conf beside the executable | src/engine/server/main.cpp:262 |
| --mode | prefill | — | — | diagnostic | prefill/decode/generate/serve/spectf/bench | src/engine/server/main.cpp:264 |
| --golden | /data/dsgb10/golden/prose | — | — | test | golden corpus; test | src/engine/server/main.cpp:265 |
| --weights | (empty) | — | — | diagnostic | fleet RANK<r>_WEIGHTS | src/engine/server/main.cpp:266 |
| --hashmap | (empty) | — | — | diagnostic | fleet RANK<r>_HASHMAP | src/engine/server/main.cpp:266 |
| --shard1 | (empty) | — | — | diagnostic | fleet ENGRAM; main.cpp:332 | src/engine/server/main.cpp:332 |
| --shard14 | (empty) | — | — | diagnostic | fleet ENGRAM; main.cpp:333 | src/engine/server/main.cpp:333 |
| --inject | off | — | — | test | test taps | src/engine/server/main.cpp:267 |
| --inject-sub | off | — | — | test | test taps | src/engine/server/main.cpp:267 |
| --no-engram | off | — | — | diagnostic | skip the Engram store | src/engine/server/main.cpp:267 |
| --wave-probe | 0 | — | — | diagnostic | wave probe | src/engine/server/main.cpp:271 |
| --wave-probe-at | -1 | — | — | diagnostic | wave probe position | src/engine/server/main.cpp:271 |
| --chunk | 8 | — | — | diagnostic | one session's rows | src/engine/server/main.cpp:274 |
| --k | 1 | — | — | diagnostic | bench rows | src/engine/server/main.cpp:274 |
| --prompt | -1 | — | — | diagnostic | bench prompt | src/engine/server/main.cpp:274 |
| --limit | -1 | — | — | diagnostic | bench limit | src/engine/server/main.cpp:274 |
| --gen | 96 | — | — | diagnostic | bench generation | src/engine/server/main.cpp:274 |
| --threads | 4 | — | — | diagnostic | bench threads | src/engine/server/main.cpp:274 |
| --layers | kLayers (40) | — | — | diagnostic | bench layers | src/engine/server/main.cpp:274 |
| --first | 0 | — | — | diagnostic | bench first layer | src/engine/server/main.cpp:274 |
| --ctx | 1024 | — | — | diagnostic | bench context | src/engine/server/main.cpp:275 |
| --steps | 64 | — | — | diagnostic | bench steps | src/engine/server/main.cpp:275 |
| --bench-stride | 0 | — | — | diagnostic | bench stride | src/engine/server/main.cpp:275 |
| --ks | 1 | — | — | diagnostic | bench k list | src/engine/server/main.cpp:276 |
| --ctxs | (empty) | — | — | diagnostic | bench context list | src/engine/server/main.cpp:276 |
| --bench-groups | (empty) | — | — | diagnostic | bench session groups | src/engine/server/main.cpp:277 |
| --no-graphs | off | — | — | diagnostic | disable graphs | src/engine/server/main.cpp:267 |
| --onset | -1 | — | — | diagnostic | bench onset | src/engine/server/main.cpp:275 |
| --per-position | off | — | — | diagnostic | per-position dump | src/engine/server/main.cpp:267 |
| --loop | off | — | — | diagnostic | generate loop | src/engine/server/main.cpp:269 |
| --ahead | 1 | — | — | diagnostic | generate ahead | src/engine/server/main.cpp:270 |
| --big | off | — | — | diagnostic | big prefill path | src/engine/server/main.cpp:269 |
| --graph-sweep | off | — | — | diagnostic | graph sweep | src/engine/server/main.cpp:269 |
| --ced | off | — | — | diagnostic | chunked exact decode | src/engine/server/main.cpp:269 |
| --exact | off | — | — | diagnostic | exact mode | src/engine/server/main.cpp:269 |
| --prefill-rows | 0 (serve 8192, else 4096) | — | — | diagnostic | main.cpp:447 | src/engine/server/main.cpp:270 |
| --temp | 0 | — | — | diagnostic | bench sampling | src/engine/server/main.cpp:287 |
| --seed | 1 | — | — | diagnostic | bench sampling | src/engine/server/main.cpp:289 |
| --top-p (engine) | 1.0 | — | — | diagnostic | bench sampling | src/engine/server/main.cpp:287 |
| --top-k | 0 | — | — | diagnostic | bench sampling | src/engine/server/main.cpp:288 |
| --batch | (empty) | — | — | diagnostic | batch contexts | src/engine/server/main.cpp:278 |
| --batch-tf | off | — | — | diagnostic | teacher-forced batch | src/engine/server/main.cpp:279 |
| --batch-rows | 1 | — | — | diagnostic | batch rows | src/engine/server/main.cpp:280 |
| --snap-all | off | — | — | diagnostic | snapshot all | src/engine/server/main.cpp:305 |
| --bgraph-bodies | 0 | — | — | diagnostic | batch graph bodies | src/engine/server/main.cpp:300 |
| --bgraph-noif | off | — | — | diagnostic | batch graph if nodes | src/engine/server/main.cpp:301 |
| --bgraph-check | off | — | — | diagnostic | batch graph check | src/engine/server/main.cpp:302 |
| --tree-probe | (empty) | — | — | diagnostic | spectf probe | src/engine/server/main.cpp:281 |
| --tree-sib | 0 | — | — | diagnostic | spectf probe | src/engine/server/main.cpp:282 |
| --seq-list | (empty) | — | — | diagnostic | spectf/generate list | src/engine/server/main.cpp:283 |
| --route-file | (empty) | — | — | diagnostic | spectf routes | src/engine/server/main.cpp:283 |
| --props | (empty) | — | — | diagnostic | spectf properties | src/engine/server/main.cpp:283 |
| --route-every | 0 | — | — | diagnostic | spectf routes | src/engine/server/main.cpp:284 |
| --chain-every | 0 | — | — | diagnostic | spectf chains | src/engine/server/main.cpp:284 |
| --head-raw | off | — | — | diagnostic | skip the coded head | src/engine/server/main.cpp:308 |
| --no-l2pf | off | — | — | diagnostic | disable L2 prefetch | src/engine/server/main.cpp:308 |
| --setenv | none | — | — | diagnostic | sets an env before the parse | src/engine/server/main.cpp:419 |
| DSGB10_LOG_LEVEL | kInfo (info) | — | — | diagnostic | info; log.h:77-90 | src/engine/common/log.h:82 |
| DSGB10_CF_TAIL | 1,0 | — | — | diagnostic | gate tail; dspark.h:354 | src/engine/dspark/dspark.h:354 |
| DSGB10_DRAFT1_GEMM | on | — | — | diagnostic | wide draft GEMMs | src/engine/dspark/dspark.cu:1459 |
| DSGB10_WIDE_SH | off | — | — | diagnostic | G2 lever; README.md:3311 | src/engine/model/model.cu:100 |
| DSGB10_WIDE_S | 6 | — | — | diagnostic | wide-step entry threshold | src/engine/server/cmd.cpp:858 |
| DSGB10_WIDE_AR | off | — | — | diagnostic | G2 lever; README.md:3311 | src/engine/model/model.cu:110 |
| DSGB10_AR_BULK | kDecodeRows+1 (17,17) | — | — | diagnostic | bulk all-reduce rows | src/engine/model/model.cu:125 |
| DSGB10_WIDE_EXACT_GQ | 0 | — | — | diagnostic | moe_rows groups | src/engine/model/model.cu:149 |
| DSGB10_R16_EXACT | 0 | — | — | diagnostic | 9..16-row exact groups | src/engine/model/model.cu:173 |
| DSGB10_GSAMPLE | 0 | — | — | diagnostic | Gumbel sampling | src/engine/model/model.cu:80 |
| DSGB10_FUSED16 | off | — | — | diagnostic | fused 9..16-row prologues | src/engine/model/model.cu:184 |
| DSGB10_TF_SESSROWS | off | — | — | test | test: long runs | src/engine/model/model.cu:1119 |
| DSGB10_TF_SOLO | off | — | — | test | test: one session | src/engine/model/model.cu:1241 |
| DSGB10_TF_DUMP | unset | — | — | test | test: sample dump | src/engine/server/main.cpp:1108 |
| DSGB10_CERT_CHECK | off | — | — | diagnostic | certified head check | src/engine/model/model.cu:1437 |
| DSGB10_CERT_FORCE | 0 | — | — | diagnostic | force the full mask | src/engine/model/model.cu:1439 |
| DSGB10_CERT_BSCALE | 1.0 | — | — | diagnostic | loosen the bound | src/engine/model/model.cu:1440 |
| DSGB10_HEADG | on | — | — | diagnostic | coded-head GEMM | src/engine/model/model.cu:1489 |
| DSGB10_ROUTE_DUMP | off | — | — | diagnostic | router dump | src/engine/model/model.cu:249 |
| DSGB10_FEAT_DUMP | unset | — | — | diagnostic | drafter features | src/engine/model/prefill.cu:220 |
| DSGB10_FEAT_RANK | 3 | — | — | diagnostic | feature rank | src/engine/model/prefill.cu:228 |
| DSGB10_PF_RSB | kCombRsBlocks,kRsBlocks,kRsBlocks (32,8,8) | — | — | diagnostic | prefill RS blocks | src/engine/model/prefill.cu:522 |
| DSGB10_RELAX | off | — | — | diagnostic | relaxed accept | src/engine/model/sample.cu:459 |
| DSGB10_RELAX_P | off | — | — | diagnostic | relaxed accept | src/engine/model/sample.cu:455 |
| DSGB10_RELAX_THRESH | -1 | — | — | diagnostic | relaxed gate threshold | src/engine/server/cmd.cpp:222 |
| DSGB10_STEP_LOG | unset | — | — | diagnostic | step log file | src/engine/server/cmd.cpp:239 |
| DSGB10_MH_DUMP | unset | — | — | diagnostic | layer 37-39 dump | src/engine/server/cmd.cpp:243 |
| DSGB10_MH_RANK | 3 | — | — | diagnostic | dump rank | src/engine/model/spec.cu:860 |
| DSGB10_CERT_LOG | off | — | — | diagnostic | cert stats log | src/engine/server/cmd.cpp:365 |
| DSGB10_BITS_LOG | unset | — | — | diagnostic | token bit log | src/engine/server/cmd.cpp:477 |
| DSGB10_FORCE_NTOP | 0 | — | — | diagnostic | top-N in the sampler | src/engine/server/serve.cpp:976 |
| DSGB10_REUSE_EXACT | 0 | — | — | diagnostic | G4 lever; README.md:3313 | src/engine/server/serve.cpp:412 |
| DSGB10_GCOUPLE | off | — | — | diagnostic | coupled drafts | src/engine/model/spec.cu:836 |
| DSGB10_WIDE_SMIN | 0 | — | — | diagnostic | wide step minimum | src/engine/model/spec.cu:1479 |
| DSGB10_CF_DBG | 0 | — | — | diagnostic | confidence gate debug | src/engine/model/spec.cu:830 |
| DSGB10_DRAFT_MAXB | 5 | — | — | diagnostic | batch draft rows; dspark.cu:722 | src/engine/dspark/dspark.h:32 |

rows 230 fixture 230

These options are not part of a shipped serve line. They exist for measurement, golden
runs, kernel tests and the engine's own batch/teacher-forced proofs. `--setenv` is the
generic escape hatch for the environment table; a shipped recipe prefers an explicit
`--setenv NAME=VALUE` over a container env because the engine reads it before the parse.

## 4. Why these values

### 4.1 Slot geometry

The sixteen-slot layout is operator-fixed: four big slots hold the full 1,048,576 positions
and twelve small ones hold `--small-ctx 262144`. The 262,144 reply ceiling is the vendor's
maximum and the launcher's default; a request that omits `max_tokens` therefore needs a slot
holding `prompt + 262,144`, which only a big slot does
(`recipes/ds4/README.md:3042-3046`). The alternative, sixteen uniform full-window slots,
does not fit the per-slot state: a 262,144-position slot is about 240 MB
(`src/engine/model/model.h:155-161`), and the 2.1.0 boot's clean capacity reading is
`model.slots units=28`, `capacity_gib=12.00` (`recipes/ds4/README.md:3053-3058`). The
admission rule is `need <= slot_ctx(s)` with `need = min(prompt + max_new, max_ctx)`
(`src/engine/server/serve.cpp:1298-1316`). The big-slot warning and its accepted trade are
recorded in `recipes/ds4/README.md:2751-2760`.

### 4.2 Draft and spec

The three stack4 levers are the draft head formats, the confidence gate and the certified
head; chat on the 320 held-out prompts moved 86.2 to 89.5 tok/s (+3.8 percent), code +2.1
percent, math +2.5 percent (`src/docs/stack4.md:5-14`). The wide64 body reaches 64 rows; the
deployed `DSGB10_WIDE=48` line and the later 64-row line are in `src/docs/wide64.md:1-6`,
`:140-158`. The cost fit `DSGB10_WIDE_COST=24,2.2,57,1.1` is the measured fit at
`src/docs/wide64.md:150`. The recipe's `--draft-head4 --draft-markov8
--setenv DSGB10_HEAD4_C1=1` is the shipped form of lever 1, and `DSGB10_CF_ALPHA=1.0` is
the calibration scale of lever 2 (`src/docs/stack4.md:12-13`).

### 4.3 Ratchet

Eight cumulative boots in one declared quartet window, receipts under
`head:~/benchmarks/aneda-ratchet-20261129/`, one directory per group. G1, G3, G5a, G5b and
G5c shipped with every gate green: 0 differing identity prompts, c1 polarity 8 refused / 52
answered / 0 error, c2 10 / 50 / 0 unchanged, needles 3/3 at both lengths, house 19/19 and
18/18, BFCL 1094/1240, and a clean record audit. G2 was measured and not shipped: C1 87.46,
C2 90.81 (-10.5 percent) with no C5/C10 gain, and the ABBA window left it out. G4 moved the
c2 polarity ids and was not shipped (`recipes/ds4/README.md:3300-3333`). The depth-0
aggregate cells are in the same table and are continuity against the profile's 7-25 percent
inter-boot band, not a speed claim.

### 4.4 OEA

`ANEDA_OEA=4,12,9` is upstream's batch-aware, lossy MoE re-route. The shipped pair's own
2026-11-18 boots read +5.4 percent at C5 and +4.0 percent at C10, C1 +4.5 percent inside the
spreads, one boot per side (`recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml:99-105`).
No measured accuracy loss on this lane's cells: house 37/37, needles 3/3 at 131k and PASS at
983,040, and 13/13 on all three rerun runs against the exact arm's 13/13, 13/13, 12/13. The
exact arm's one miss is `shell-repro-rounding`, which OEA never lost, so pass counts separate
nothing (`recipes/ds4/AGENTIC-BATTERY.md:192-196`). The agentic battery's own numbers are
13/13, median 9.6 s, worst 12.0 s, total 108.1 s for the OEA run against 8.1 s median, 26.0 s
worst and 126.2 s total for the exact run.

### 4.5 Copy drafts

The measured table on four GB10s, one request at a time, decode tok/s: a 1K-token file
rewrite moves 164 to 365-370, a 4K rewrite 164 to 459-465, an 8K rewrite 169 to 468, and a
numbered listing sent as `prediction` 163 to 432. A wrong prediction costs 164 to 166, and
chat/code/math with nothing to copy is 107.1 to 107.2. Texts are identical in every row: 0
of 219,356 emitted tokens differ in their logit bits (`src/docs/copy.md:15-27`). The exact
wide bodies are what keep a copy step's logits identical to a one-row step
(`src/docs/copy.md:45-62`).

### 4.6 Runtime, disk and timeouts

The engine reads a per-rank 72.38 GiB weight file and 50.7 GB of Engram shards, about 130 GB
a node, so the launcher refuses a `/cache/runtime` that is not sparkrun's runtime-cache bind
mount (`recipes/ds4/mods/aneda-launcher/README.md:27-30`, `:85-91`). The 100 GiB
`MemAvailable` and 150 GiB disk gates are fail-closed: a GB10 OOM can hang the box
(`launch.sh:116-117`, `:408-410`). The page-cache eviction before the engine starts is the
fix for a starved boot whose CUDA free-memory query saw only 0.92 GiB device-free while
23.6 GiB of the previous boot's file pages sat reclaimable
(`recipes/ds4/README.md:3053-3058`). The RDMA gate is the 2026-11-17 shape: an image with
`libibverbs` but no `ibverbs-providers` aborted every rank with `RDMA device ... not found`
after the one-time artifact work (`recipes/ds4/mods/aneda-launcher/README.md:79-83`). A
dead serve must end its container; ranks 1-3 run the engine as a supervised child, and the
fatal path stages the logs before the container exits
(`recipes/ds4/mods/aneda-launcher/README.md:225-233`).

### 4.7 Front-end arguments

`--max-tokens` is one value for both the default and the hard cap; the old 32,768 clamped a
larger request silently and reported `finish_reason: length`
(`recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml:111-115`). The Aneda launcher's
default is 262,144 (`launch.sh:566-568`), and the recipe sets the same. `--hold-s 600` is how
long a request waits while the engine is down before a 503 with `Retry-After: 60`
(`recipes/ds4/mods/aneda-launcher/README.md:149`). `--stream-tool-args` is PR #7: stream a
tool call's name early and its arguments as they arrive (`recipes/ds4/mods/aneda-launcher/README.md:147`).
`--prediction` is ratchet G5c: client text as drafts, c2 polarity and determinism unchanged
(`recipes/ds4/README.md:3316`). `--vision-addr` points at the checkpoint's own ViT on rank 0;
without it image requests are refused (`launch.sh:516-521`).

### 4.8 Weightless

The shipped vector is GLP-27, derived against the checkpoint revision the recipe pins
(`1bae0e10`). The recipe serves it at alpha 2.0 over layers 11-37. The measured GLP-27 boot
is in section 2.5; the two-name contract, the steering math and the protocol are in
`recipes/ds4/README.md:3060-3116`. The vector is staged by `mods/glp-vector-stage`, which
verifies the published sha256 and fails the launch rather than serve unsteered
(`recipes/ds4/mods/glp-vector-stage/README.md:32-37`). The 2026-11-29 60-prompt polarity set
at alpha 2.0 read 8 refused stock, 0 steered, the same 8 ids moved; upstream's weaponize32
ladder reads 20/32 stock and 8/32 at alpha 2.0 (`recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:69-71`).

## 5. Aneda versus Picom ds41f

The two arms are the same engine family. Aneda is a fork that adds the GLP steering series,
`--small-ctx`, structured logging and the `src/` rename; Picom is the upstream v2.0 line
with the registry's PR #7, #40 and #38 patches. The tables below separate what is inherited
from what one side adds.

### 5.1 Inherited unchanged

| area | Aneda | Picom ds41f | evidence |
|:--|:--|:--|:--|
| Engine core | C++/CUDA TP=4, one process per node, `dsgb10_rank` | same | `recipes/ds4/Dockerfile.aneda-ds41f:200-211`; `Dockerfile.picom-ds41f:181-192` |
| Ring and fleet | switched RoCE ring, `fleet.conf`, `--rank --mode serve --fleet --socket` | same | `launch.sh:425-429`; `picom-launcher/launch.sh` engine invocation |
| Slot admission | `need <= slot_ctx(s)`, small slots first | same | `src/engine/server/serve.cpp:1298-1316` |
| Wide64 | 17-64 row wide body, `WIDE`, `WIDE_COST` | same | `src/docs/wide64.md:1-6` |
| BUDGET/DRAFT1 | gate budget and one-pass drafter | same | `src/engine/server/cmd.cpp:853-859`; `src/engine/model/spec.cu:49-57` |
| Draft and Markov heads | MXFP4/FP8 head, FP8 Markov head | same | `src/engine/dspark/dspark.cu:710-714` |
| CERT | certified LM head, FP8 coarse read plus bound | same | `src/engine/model/model.cu:1405-1445` |
| OEA | batch-aware MoE re-route `4,12,9` | same | `src/engine/kernels/moe.cu:1980-1990` |
| Copy drafts and `prediction` | matcher, copy windows, exact bodies, `kFlagPrediction` | same | `src/engine/server/copy.h`; `src/docs/copy.md` |
| Disk and state tiers | `--disk-gib`, `--keep-gib`, snapshots, kept sessions | same | `src/engine/server/main.cpp:285-296` |
| `dsfront` base protocol | version 2, 72-byte SUBMIT, OpenAI surface | same | `src/frontend/src/protocol.rs:7-13` |
| Vision | checkpoint ViT on rank 0, `--vision-addr` | same | `launch.sh:486-521` |
| Launcher structure | `run.sh`, `launch.sh`, `fleet-render.sh`, `rendezvous.py` | same | `recipes/ds4/mods/aneda-launcher/`; `mods/picom-launcher/` |
| Python base | torch 2.11+cu130, Pillow, numpy, safetensors, PyAV | same | `Dockerfile.aneda-ds41f:191-198`; `Dockerfile.picom-ds41f` runtime stage |

### 5.2 Aneda adds

| area | what | evidence |
|:--|:--|:--|
| GLP reader | header-only GGUF reader, spec 1 and 3, refuses any file it cannot apply exactly | `src/engine/model/glp.h` |
| Per-row steer | `StepIn::steer`, `ops::steer_rows`, `ops::steer_rows_mean`, the attention writer | `src/engine/model/ops.h:117-121`; `src/engine/model/model.cu:1469-1478` |
| Protocol v2 | `SubmitFlags::kFlagSteer` bit 32, 72-byte header, `HelloEngine::caps` bit 0 | `src/frontend/src/protocol.rs:32-34`, `:115-120` |
| Second name | `--steer-model-name`, strict selector, both names in `/v1/models`, `DSFT0002` | `src/frontend/src/server.rs:186-188`, `:342-346`; `src/frontend/src/session.rs:95` |
| Mixed slots | `--small-ctx`, big and small slots in one deployment | `src/engine/server/main.cpp:299`; `src/engine/model/model.cu:209-224` |
| Structured logging | `event=` records on the engine, front, vision, launcher and mods | `src/engine/common/log.h:77-95`; `aneda-structured-logging.patch` |
| Tree rename | `ds41f-4xgx10-switchless/` to `src/`, build root `/aneda` | `Dockerfile.aneda-ds41f:41-51`, `:115-133` |
| Toolchain | CUDA 13.5.0, tokio 1.53.3, Rust 1.90.0 | `Dockerfile.aneda-ds41f:35-37`, `:55` |
| Vector staging | `glp-vector-stage` resolves, verifies and stages the GGUF | `recipes/ds4/mods/glp-vector-stage/run.sh` |
| Weightless alias | the second served name and its projection | `recipes/ds4/README.md:3078-3116` |
| Launcher extras | `logprefix.py`, `staging_record.py`, `stallprobe.py` | `recipes/ds4/mods/aneda-launcher/` |

### 5.3 Picom-only

| area | what | evidence |
|:--|:--|:--|
| Environment names | `PICOM_*` rather than `ANEDA_*` | `recipes/ds4/mods/picom-launcher/README.md:105-126` |
| Image | `ghcr.io/littlecedar/dgx-picom-ds41f@sha256:cecd0557547407fa56ecf695607bf6c51fcf6dc22b566067f6fc094783c17799`, tag `ds41f-22a39ac` | `recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml:34` |
| Source | Picom-code/pico-dgx-ds4 `22a39ac2` (v2.0) plus PR #7, #40, #38, #55 and #58 | `Dockerfile.picom-ds41f:40-87` |
| No GLP | no steering reader, no second name; one served name | `Dockerfile.picom-ds41f:76-78` |
| No `--small-ctx` | small slots are `max_ctx / 8` = 131,072 | `recipes/ds4/README.md:2751-2754` |
| PR #38 interleave | `--interleave-pct`, 0 by default; the 50 percent experiment is a `zz-` arm | `Dockerfile.picom-ds41f:69-72` |
| Patch files | `picom-pr7-stream-tool-args.patch`, `picom-pr40-unit-interval.patch`, `picom-pr38-interleave.patch`, `picom-pr55-engram-prefault.patch`, `picom-pr58-weight-map.patch` | `Dockerfile.picom-ds41f:84-87` |
| Prefill chunk | `--prefill-rows 16384 --snap-every 2048` in the shipped engine args | `recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml:93-100` |
| Output ceiling default | launcher `PICOM_MAX_TOKENS=32768`; the recipe raises it to 262,144 | `recipes/ds4/mods/picom-launcher/README.md:123` |
| Slot-cap declaration | `defaults.max_num_seqs: 16` for the benchmark pp guard | `recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml:117-122` |
| Model revision | `08c8657f`, the lane's shipped template pin | `recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml:7-9` |
| Image-prefix probe | `mods/picom-image-prefix-probe` on rank 0 | `recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml:67-71` |

### 5.4 The two images and builds

| image | source | patches over the source | toolchain | digest |
|:--|:--|:--|:--|:--|
| `ghcr.io/littlecedar/dgx-picom-ds41f:ds41f-22a39ac` | Picom-code/pico-dgx-ds4 `22a39ac2` (v2.0) | PR #7, PR #40, PR #38, PR #55, PR #58, tokio 1.53.3 lock move | CUDA 13.5.0, Rust 1.90.0 | `sha256:cecd0557547407fa56ecf695607bf6c51fcf6dc22b566067f6fc094783c17799` |
| `ghcr.io/littlecedar/aneda` version 2.2.0 | littlecedar/aneda `ef5a3a3` (`aneda-v2.0`) | PR #40 only; the fork carries PR #7, steering, logging, `--small-ctx`, 1214 encoding and strict GLP conformance | CUDA 13.5.0, Rust 1.90.0, tokio 1.53.3 | `sha256:ef7159183830c8d36114519026c9d90a215082a55bdfdc1fdf9450db624006fd` |

Both builds compile `sm_121a` only, gate the four executed binaries on `AArch64`, and gate
the RDMA user space with `ibv_devinfo -l` and the mlx5 provider (`Dockerfile.aneda-ds41f:135-144`,
`:183-190`; `Dockerfile.picom-ds41f:122-131`, `:196-202`). The Aneda build additionally runs
`glp_test`, `submit_test` and `inflight_test` as build gates (`Dockerfile.aneda-ds41f:125-133`).

## 6. Shipped argv

### 6.1 Lossless engine argv

`ANEDA_ENGINE_ARGS` (`recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:128-144`):

```
--max-ctx 1048576 --slots 16 --big-slots 4 --small-ctx 262144
--setenv DSGB10_BUDGET=1
--setenv DSGB10_DRAFT1=6 --setenv DSGB10_WIDE=64
--setenv DSGB10_WIDE_COST=24,2.2,57,1.1
--draft-head4 --draft-markov8 --setenv DSGB10_HEAD4_C1=1
--setenv DSGB10_CF_ALPHA=1.0 --setenv DSGB10_CERT=1
--setenv DSGB10_GATE_SEP=1
--setenv DSGB10_PF_TUNE=hc,small,down
--setenv DSGB10_L2PF=d:d0=50,da=40,db=60,dh=35/c2:plan=wqa+wqb+woa+wob+gate+sh13+sh2,u1=wob,u2=wob,u3=wob,u4=sh2,w1=110,w2=50,w3=20,w3i=40,w4=60
--setenv DSGB10_DRAFT_MAX=7 --setenv DSGB10_DRAFT_DYN=5
--setenv DSGB10_EXACT_SOLO=136 --setenv DSGB10_NORM_EXACT=1
--setenv DSGB10_WIDE_EXACT=95 --setenv DSGB10_WIDE_EXACT_MT=2
--setenv DSGB10_COPY=1 --setenv DSGB10_COPY_ROWS=64
--setenv DSGB10_COPY_ENTER=32 --setenv DSGB10_COPY_SHARED=0
--setenv DSGB10_COPY_SW=1 --setenv DSGB10_COPY_DELTA=1
--setenv DSGB10_COPY_LOG=1
```

### 6.2 OEA engine argv

`ANEDA_ENGINE_ARGS` (`recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:114-120`):

```
--max-ctx 1048576 --slots 16 --big-slots 4 --small-ctx 262144
--setenv DSGB10_BUDGET=1
--setenv DSGB10_DRAFT1=6 --setenv DSGB10_WIDE=64
--setenv DSGB10_WIDE_COST=24,2.2,57,1.1
--draft-head4 --draft-markov8 --setenv DSGB10_HEAD4_C1=1
--setenv DSGB10_CF_ALPHA=1.0 --setenv DSGB10_CERT=1
```

The OEA twin adds `ANEDA_OEA: "4,12,9"` and drops the ratchet levers, the copy set and
`--prediction` (`recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml:121`, `:144`).

### 6.3 Launcher-appended engine tokens

`launch.sh` appends the per-rank and runtime tokens to `ANEDA_ENGINE_ARGS`
(`recipes/ds4/mods/aneda-launcher/launch.sh:415-429`):

```
dsgb10_rank --rank <0-3> --mode serve --fleet <ROOT>/fleet.conf   --socket <ROOT>/run/engine.sock --disk-dir <ROOT>/spill --disk-tag arm --keep-gib 0
```

`--rank` is `ANEDA_NODE_RANK`; `--mode serve` is fixed; `--fleet`, `--socket`,
`--disk-dir` and `--disk-tag` come from the launcher's runtime root; `--keep-gib 0` keeps
no session on disk. The launcher also sets `DSGB10_RING_DIRECT` from `ANEDA_RING_DIRECT` and
`DSGB10_CF_MLP` to the image's file, and appends `--setenv DSGB10_OEA=<value>` only when
`ANEDA_OEA` is non-empty (`launch.sh:415-423`).

### 6.4 `dsfront` invocation

```
dsfront serve   --listen 127.0.0.1:8000 --listen <node>:8000   --engine-socket <ROOT>/run/engine.sock   --admin-socket <ROOT>/run/front.admin   --table-file <ROOT>/run/front.table   --hold-s 600   --tokenizer <MODEL>/tokenizer.json   --model-name deepseek-ai/DeepSeek-V4.1-Flash-1017   --encoding 1017   --max-tokens 262144   --vision-addr 127.0.0.1:18950   --stream-tool-args   --steer-model-name deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless   --prediction
```

The last two tokens are `ANEDA_FRONT_ARGS` on the lossless arm; the OEA twin keeps only
`--steer-model-name` (`launch.sh:565-591`; `recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:170`;
`...-oea.yaml:144`).

### 6.5 The 1214 suite

The 1214 checkpoint (`deepseek-ai/DeepSeek-V4.1-Flash-1214` at
`1589ebaad349c28fa53ee02584ff0b48c1728522`, MIT, ungated) keeps the 1017 config and tensor
map. It adds two shipped recipes: the OEA production twin
`recipes/ds4/deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml`
(`ANEDA_OEA=4,12,9`, no `--prediction`) and the lossless sibling
`recipes/ds4/deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml` (no OEA, the full ratchet stack and
`--prediction`). Both serve `deepseek-ai/DeepSeek-V4.1-Flash-1214` and
`deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless`, set `ANEDA_ENCODING: "1214"`, and pin
the vector through `GLP_REPO`, `GLP_REVISION`, `GLP_FILE` and `GLP_SHA256`.

The vector is `msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40` at
`6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2` (MIT; GGUF license apache-2.0): file
`glp.dsv41-flash-1214-GLP-40-L1-30.gguf`, sha256
`8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633`, content_sha256
`59a8ced8ef231d81544de76559a407c48258a1aadd9efb60bb035c0c1836f4cf`, spec 3,
`hc_fold_pre_engram`, layers 1-30, alpha 1.0. `glp-vector-stage` resolves the env pins into
the hub cache and stages `/cache/runtime/glp/vector.gguf`; sparkrun keys the runtime cache by
model@revision, so the 1017 and 1214 leaves never share the file. The engine reader verifies
`glp.content_sha256` over the tensor bytes and refuses a direction outside the unit-norm
tolerance instead of renormalizing it. `dsfront --encoding 1214` uses the 1214
`tokenize_prompt` control-token spans and plain-BPE text, with grounding markers special
only in assistant fields. The launcher's `ANEDA_ENCODING` default remains 1017 until the 1017
pair is retired; the 1214 recipes override it explicitly.
`glp-vector-stage` reads `GLP_REPO`, `GLP_REVISION`, `GLP_FILE` and `GLP_SHA256` from the
recipe env (defaults are the 1017 pins above), so another checkpoint's vector can use the
same mod without changing the script. Sparkrun keys the runtime cache leaf by
model@revision, and the mod verifies the digest before copying to
`/cache/runtime/glp/vector.gguf`.

The DeepSeek-V4.1-Flash-1214 measurement is in
[`comparison-1017-1214.md`](comparison-1017-1214.md): the 1214 recipes remain an experiment
and this 1017 pair stays the shipped production arm.

## 7. Provenance

- Lane documentation: `recipes/ds4/README.md:3011-3333` (the Aneda section, the two-name
  contract, the steering math, the GLP-27 boot, the OEA twin and the ratchet).
- Launcher: `recipes/ds4/mods/aneda-launcher/README.md` (the tail exchange, artifacts, knobs,
  log records, the RDMA gate and the dead-serve postmortem).
- Vector staging: `recipes/ds4/mods/glp-vector-stage/README.md` and `run.sh` (GLP-27 at
  `b16335ab`, sha256 `24e97d41...442e`).
- Engine source at `ef5a3a3`: `src/engine/server/main.cpp` (parser and post-parse defaults),
  `src/engine/model/glp.h` (the reader, the arithmetic and the refusals),
  `src/engine/model/ops.cu` (the steering kernels), `src/engine/model/model.cu` (the apply
  site and the environment defaults), `src/engine/model/spec.cu` (the draft and wide
  defaults), `src/engine/server/copy.h` (the copy knobs), `src/engine/server/cmd.cpp` (the
  gate and budget defaults), `src/engine/comm/ring.cpp` (the ring defaults),
  `src/frontend/src/main.rs` (the front defaults), `src/frontend/src/protocol.rs` (the v2
  wire) and `src/frontend/src/server.rs` (the name selector).
- Engine documentation: `src/docs/stack4.md` (the three levers), `src/docs/wide64.md` (the
  wide body and the cost fit), `src/docs/copy.md` (the copy measurements and the exact
  bodies).
- Receipts: `head:~/benchmarks/glp-v3-20261129/` (the GLP-27 boot),
  `head:~/benchmarks/aneda-ratchet-20261129/` (the eight cumulative boots),
  `head:~/benchmarks/aneda-boot-20261128/` (the 2026-11-28 live boot),
  `head:~/benchmarks/picom-prod-20261118/` (the Picom pair's boots and the agentic battery).
- Builds: `recipes/ds4/Dockerfile.aneda-ds41f`, `recipes/ds4/Dockerfile.picom-ds41f`,
  `recipes/ds4/aneda.version`.
- Commits: the fork's `ef5a3a3` is the 2.2.0 image's source (`9c474a0` was 2.1.3's); the
  registry's `aneda-weightless-steering.patch`, `aneda-structured-logging.patch` and the
  Picom patches are the tracked series.

### 7.1 Notes on stale pointers

Three prose pointers in the tree lag the code and are worth knowing when reading the
recipes:

1. The 1017 recipes' comments point at `docs/glp.md` in the engine tree; at the pin the GLP
   contract is `src/engine/model/glp.h` and the lane README. The comment is stale.
2. The `glp-vector-stage` README described the older GLP-39 vector; it now documents the
   1017 default and the env overrides for the 1214 GLP-40 pins.
3. The launcher README's `ANEDA_MAX_TOKENS` row said every slot holds the full 1,048,576
   positions; after `--small-ctx` only the four big slots do. The row is corrected in this
   change, and the recipe's comment is the shipped truth.
