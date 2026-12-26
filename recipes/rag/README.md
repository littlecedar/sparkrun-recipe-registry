# RAG lane — `recipes/rag/`

_Brought to you by Little Cedar Group._

Retrieval recipes — embedding encoders and multimodal cross-encoder rerankers — served on a
single DGX Spark (GB10, 128 GB unified memory, TP=1). Merged from the former `recipes/embed/`
and `recipes/rerank/` lanes on 2026-12-15; both moved out of `recipes/qwen3/` on 2026-10-10.

## Embedding encoders

Embedding encoders — two multimodal Qwen3-VL arms and two text-only Qwen3 arms — served with
vLLM's pooling runner, plus the Mistral multimodal encoder on its own Transformers server.

The four vLLM encoders are **pooling engines**: they expose `/v1/embeddings` (+ vLLM's Cohere
`/v2/embed`), `/health`, and `/v1/models` — and **no `/chat/completions`**. All four recipes
therefore disable sparkrun's default inference probe (`readiness: inference: false`, port +
`/health` only); the chat-completion probe can only time out, and `sparkrun run` would then
exit 1 on a healthy server.

Flags: 🌲 lcg_favorite · 👀 vision · 📶 embedding · 🤏 smol.

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [qwen3-vl-embedding-2b-vllm-b12x](#qwen3-vl-embedding-2b-vllm-b12x)
- [qwen3-vl-embedding-8b-awq-4bit-vllm-b12x](#qwen3-vl-embedding-8b-awq-4bit-vllm-b12x)
- [qwen3-embedding-0.6b-vllm-b12x](#qwen3-embedding-06b-vllm-b12x)
- [skill-venus-embedding-0.6b-vllm](#skill-venus-embedding-06b-vllm)
- [mistral-multimodal-embed-1b-transformers](#mistral-multimodal-embed-1b-transformers)
- [Reranker recipes](#reranker-recipes)
  - [qwen3-vl-reranker-2b-vllm-b12x](#qwen3-vl-reranker-2b-vllm-b12x)
  - [qwen3-vl-reranker-8b-vllm-b12x](#qwen3-vl-reranker-8b-vllm-b12x)
- [Ports and the `:8010` collision](#ports-and-the-8010-collision)
- [Serving the encoder correctly (client contract)](#serving-the-encoder-correctly-client-contract)
- [Pooling endpoints — the client contract](#pooling-endpoints--the-client-contract)
- [Attic index](#attic-index)

## qwen3-vl-embedding-2b-vllm-b12x

[Qwen/Qwen3-VL-Embedding-2B](https://huggingface.co/Qwen/Qwen3-VL-Embedding-2B) —
multimodal embedding encoder, the low-cost tier, sized to colocate with the 2B reranker on
one Spark.

| | |
|---|---|
| params / dtype | 2B (2127.5M) · bf16 |
| weights on disk | 4.26 GB (single `model.safetensors`, 4,255,140,312 bytes) |
| TP / nodes | 1 / 1 |
| port | 8010 (the reranker holds 8011) |
| `gpu_memory_utilization` | 0.25 |
| context / batching | `max_model_len: 32768`, `max_num_batched_tokens: 16384`, `max_num_seqs: 32` |
| cpu_mask | `5-9` (fast X925 cluster half; solo: `-o cpu_mask=5-9,15-19`) |
| flags | `--runner pooling --convert embed --limit-mm-per-prompt '{"image": 4, "video": 1}' --attention-backend b12x --block-size 128 --load-format instanttensor` |
| tags | 🌲 lcg_favorite · 👀 vision · 📶 embedding · 🤏 smol |
| license | Apache-2.0 |

`--gpu-memory-utilization` is an **absolute cap on total device usage**, so the encoders and
rerankers that share a host must have caps that SUM to a safe fraction: this 0.25 + the 2B
reranker's 0.30 = 0.55 of 121 GB, in either startup order. Raising one without lowering the
other risks a startup `ValueError` in whichever engine launches second.

Knob notes carried out of the recipe's YAML comments (2026-10-14):

- `port: 8010` is distinct from the 2B reranker's 8011 so both engines can be up at once on one
  host.
- `max_model_len: 32768` is a deliberate cap, not the model's ceiling (native capacity is
  262,144); a long-document embed needs the room.
- `max_num_batched_tokens: 16384` is the first knob to raise for more throughput per step — this
  workload is prefill-bound, so that budget, not `max_num_seqs`, sets the profiled peak.
- `dtype: bfloat16` is explicit because the siblings declare `float32` inside `text_config`, and
  auto-resolution would double the footprint of a model we intend to colocate.

## qwen3-vl-embedding-8b-awq-4bit-vllm-b12x

[gonuit/Qwen3-VL-Embedding-8B-AWQ-4bit](https://huggingface.co/gonuit/Qwen3-VL-Embedding-8B-AWQ-4bit)
— 4-bit W4A16 quant of [Qwen/Qwen3-VL-Embedding-8B](https://huggingface.co/Qwen/Qwen3-VL-Embedding-8B),
the quality tier that still fits one Spark. Accepted by vLLM's compressed-tensors path
(`W4A16_ASYM`, served by `MarlinLinearKernel`); the vision tower is deliberately excluded
from quantization.

| | |
|---|---|
| params / dtype | 8B · awq4 (W4A16) |
| weights on disk | 6.01 GB |
| TP / nodes | 1 / 1 |
| port | 8012 (8010 embed-2B, 8011 rerank-2B, 8012 embed-8B) |
| `gpu_memory_utilization` | 0.30 |
| context / batching | `max_model_len: 32768`, `max_num_batched_tokens: 16384`, `max_num_seqs: 32` |
| cpu_mask | `5-9,15-19` (whole fast cluster; colocated: `-o cpu_mask=5-9`, reranker on `15-19`) |
| flags | `--runner pooling --convert embed --limit-mm-per-prompt '{"image": 4, "video": 1}' --attention-backend b12x --block-size 128 --load-format instanttensor` |
| tags | 🌲 lcg_favorite · 👀 vision · 📶 embedding · 🤏 smol |
| license | Apache-2.0 |

**Do not size memory from `sparkrun recipe vram`'s "Model weights" line.** For a 4-bit
checkpoint that line falls back to `param_count × dtype_bytes` (0.5 B/param for awq4) and
printed 3.73 GB here — the same number it prints for the 2B bf16 model — against a real
**6.01 GB** on disk. Verify against `model.safetensors.index.json` `metadata.total_size`
instead. This encoder colocates with `Qwen/Qwen3-VL-Reranker-8B` on one GB10:
32.80 + 32.24 = **65.03 GiB of 121.69 GiB (53%)** at the shipped 0.30/0.30 caps, ~57 GiB
still free.

- **Pooling ladder (2026-11-03, tp12, `.35`):** **C1 15.50 · C2 17.39 · C5 20.84 · C10 22.20
  units/s** (100 embed requests per cell, 256-token texts, batch 1, instructed chat template;
  100/100 ok at every cell, p50 65.0 / 115.7 / 241.9 / 453.1 ms) — house: n/a (pooling lane, the
  chat suite cannot address `/v1/embeddings`). Receipt
  `~/benchmarks/tp12-20261103/qwen3-vl-embedding-8b-awq-4bit-vllm-b12x/` (`ladder.json`,
  `house.log`).

## qwen3-embedding-0.6b-vllm-b12x

[Qwen/Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) — text-only
embedding encoder, the lane's cheap/fast tier next to the two VL pairs. Pinned to commit
`97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` (public, Apache-2.0, `lastModified`
2026-04-20). **Measured 2026-11-07** on `.35` through the campaign driver — **C1 41.2 · C2 59.6 ·
C5 141.4 · C10 198.7 units/s**, 100/100 ok on every rung; the cells, the quality pass and the
cold-cache lesson are in §Measurement below.
| | |
|---|---|
| params / dtype | 0.6B (~596M: 1.19 GB of bf16 weights), `hidden_size` 1024, 28 layers · bf16 |
| weights on disk | 1.19 GB (single `model.safetensors`, 1,191,586,416 bytes) |
| embedding width | **1024** (`1_Pooling/config.json` `word_embedding_dimension`; last-token pooling + Normalize in `modules.json`) |
| TP / nodes | 1 / 1 |
| port | 8010 (the lane's embed slot; never co-resident with the 2B/8B encoders — an alternative tier, not a co-tenant) |
| `gpu_memory_utilization` | 0.15 |
| context / batching | `max_model_len: 32768`, `max_num_batched_tokens: 16384`, `max_num_seqs: 32` |
| cpu_mask | `5-9,15-19` (whole fast X925 cluster; solo arm) |
| flags | `--runner pooling --convert embed --attention-backend b12x --block-size 128 --load-format instanttensor` |
| tags | 🌲 lcg_favorite · 📶 embedding · 🤏 smol |
| license | Apache-2.0 |
`--convert embed` is load-bearing for the same reason it is on the VL arms: `config.json`
declares the plain generative `Qwen3ForCausalLM`, so without the pin vLLM auto-resolves through
its default table. `--limit-mm-per-prompt` and `--trust-remote-code` are deliberately absent —
this checkpoint has no multimodal placeholders and no `auto_map`. The served id is declared, not
rendered from `{model}`: a launch rebinds `{model}` to the prepared snapshot path, which would
advertise the cache path instead of `Qwen/Qwen3-Embedding-0.6B`.
```bash
sparkrun run @littlecedar/qwen3-embedding-0.6b-vllm-b12x
```
### Measuring it
```bash
sparkrun benchmark pooling recipes/rag/qwen3-embedding-0.6b-vllm-b12x.yaml \
  --profile benchmarking/pooling-ladder-embed.yaml --skip-run --fresh -H <node> --cluster WOPR \
  -b dimension_check=1024 --output <dir>/ladder.yaml
```
`-b dimension_check=1024` is mandatory: the profile checks reply width against the 8B encoder's
4096 and refuses every reply otherwise. `tools/run-arm.sh` supplies it from the arm name (the
`*-0.6b-*` case), so a campaign boot takes it automatically. Two more instrument facts for a
quality pass rather than a cell:
- **Prompt shape.** This checkpoint's `config_sentence_transformers.json` publishes `query`
  (`Instruct: Given a web search query, retrieve relevant passages that answer the query` +
  `Query:`) and `document` (`""`) prefixes with `default_prompt_name: null` — there is **no
  `default` prefix**, so `/v2/embed` with `input_type: "default"` is not this model's contract;
  send the query prefix as the chat form's system message (the shape §Serving the encoder
  correctly describes).
- **Instruction default.** `tools/pooling-bench.py` defaults `--instruction` to the VL encoder's
  `Represent the user's input.` Cells are unaffected (it changes a handful of prompt tokens, not
  the instrument), but a retrieval-quality comparison must pass this model's own prefix — the
  `prompts.query` value verbatim, real newline before `Query:` included:
  `-b instruction=$'Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:'`.

Boot traps a first launch has to clear:
- **`:8010` on `.30`** is held by `beegfs-mgmtd`, so this arm can never bind there;
  `tools/run-arm.sh` refuses that node by name instead of launching into `EADDRINUSE`. Schedule
  it elsewhere.
- **Launch-log check.** vLLM must not print a bare generative resolution for this checkpoint;
  after readiness, `/v1/embeddings` must answer **1024** floats per input (the ladder's
  dimension check fails loudly if not) and `/v1/models` must list `Qwen/Qwen3-Embedding-0.6B`.

### Measurement (2026-11-07)

Pooling ladder on `.35` through the campaign driver, 100 requests per rung, 256-token texts, batch 1,
`-b dimension_check=1024`: **C1 41.2 (p50 23.8 ms) · C2 59.6 · C5 141.4 · C10 198.7 units/s**, with
**100/100 ok on every rung** and no parse errors. One unit here is one request on a 100-request
rung, so units/s and request/s coincide on this cell — that is a property of the rung, not of the
arm, and it is why these cells are quoted in the lane's units and never as decode t/s. The quality
pass on the same serve: **1024-d on all 11 vectors**, distinct-input cosine **0.0959**, same-input
distance **0.000** (< 1e-3) — the shape and repeat-stability checks this encoder's contract needs,
not a retrieval score. Receipt
`~/benchmarks/embed2-20261107/receipts/qwen3-embedding-0.6b-vllm-b12x.json`; window
`~/benchmarks/tp12-20261107/qwen3-embedding-0.6b-vllm-b12x/`.

**Cold-cache lesson, and why the command carries `--revision`.** The first boot of this arm failed
with `LocalEntryNotFoundError`: the pinned revision was in the shared cache as a bare snapshot, with
no weight files, no `refs/main` and no `trees` entry, so the engine's offline lookup resolved
nothing. It was fixed **cache-side** — the weights, `refs/main` and the trees entry written for the
pin — and the arm re-ran to the cells above; the failed attempt is kept as
`…/qwen3-embedding-0.6b-vllm-b12x.prev-052912/`, with the root `embed-20261107` window holding the
failure. The command now passes `--revision {model_revision}` so the engine resolves the pinned
commit directly instead of depending on `refs/main`; the measured weights are that same snapshot, so
the cells above stay valid.

**The two VL encoders still omit `--revision`** and rely on `refs/main`, i.e. the same cold-cache
exposure, unmeasured. Add the flag there when each is next boot-gated; do not edit them just for
this.

## skill-venus-embedding-0.6b-vllm

[inclusionAI/Skill-Venus-Embedding-0.6B](https://huggingface.co/inclusionAI/Skill-Venus-Embedding-0.6B)
— text-only skill-retrieval encoder, a fine-tune of
[Qwen/Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) on the same
`Qwen3Model` pooling architecture (595.8M params, 1,024-dim). Pinned to commit
`33d060aee1b6f08623f4b65586d3aa74aabab74a` (public, Apache-2.0). **Measured 2026-12-02** on `.31`
through `tools/run-arm.sh` in the idle-fill window — **C1 44.6 · C2 59.0 · C5 140.0 · C10 201.8
units/s**, 100/100 ok on every rung and 1024-d on all vectors; retrieval quality is still
unmeasured.

| | |
|---|---|
| params / dtype | 0.6B (595.8M) · F32 weights, served bf16 |
| weights on disk | 2.38 GB (F32 `model.safetensors`; casts to ~1.19 GB of bf16 at load) |
| embedding width | **1024** (`hidden_size`; cosine similarity) |
| TP / nodes | 1 / 1 |
| port | 8010 (the lane's embed slot; an alternative tier, not a co-tenant) |
| `gpu_memory_utilization` | 0.15 |
| context / batching | `max_model_len: 32768`, `max_num_batched_tokens: 16384`, `max_num_seqs: 32` |
| cpu_mask | `5-9,15-19` (whole fast X925 cluster; solo arm) |
| flags | `--runner pooling --convert embed --attention-backend b12x --block-size 128 --load-format instanttensor` |
| tags | 📶 embedding · 🤏 smol |
| license | Apache-2.0 |

`--convert embed` is pinned even though this checkpoint's `config.json` already declares
`Qwen3Model` (the base arm's declares the generative `Qwen3ForCausalLM`): the served contract is the
lane's pooling runner either way. The served id is declared, not rendered from `{model}`, for the
same reason as the base arm.
```bash
sparkrun run @littlecedar/skill-venus-embedding-0.6b-vllm
```
### Measuring it
```bash
sparkrun benchmark pooling recipes/rag/skill-venus-embedding-0.6b-vllm.yaml \
  --profile benchmarking/pooling-ladder-embed.yaml --skip-run --fresh -H <node> --cluster WOPR \
  -b dimension_check=1024 --output <dir>/ladder.yaml
```
`-b dimension_check=1024` is mandatory for the same reason as the base arm: the profile checks
reply width against the 8B encoder's 4096. `tools/run-arm.sh` supplies it from the arm name (the
`*-0.6b-*` case), so a campaign boot takes it automatically. A retrieval-quality pass must pass this
checkpoint's own query prefix — the `prompts.query` value from its
`config_sentence_transformers.json` verbatim, real newline before `Query:` included:
`-b instruction=$'Instruct: Given an agent\'s search query, retrieve skills that provide the knowledge or procedures needed to address it.\nQuery:'`.
The document prefix is empty (`"document": ""`) and there is no `default` prefix
(`default_prompt_name: null`), as on the base arm: the two caller forms in §Serving the encoder
correctly still apply, but a `/v2/embed` request must set `input_type` to `query` or `document` —
`default` is not this model's contract.

**Boot note (2026-12-01).** The first attempt failed on a 1,410 B config-only snapshot — vLLM:
`Cannot find any model weights with …/snapshots/33d060…`. Once the body was staged on the pool
(snapshot 2,394,590,020 B, every LFS file's sha256 equal to the Hub oid), the same pin booted:
`/v1/models` 200 at TTR 318.9 s and `POST /v1/embeddings` 200 with a 1,024-d vector. The rate cells
above come from receipt `~/benchmarks/idle-fill-20261202/skill-venus-embedding-0.6b-vllm/`
(`house.yaml`: `ladder: ok`); the boot receipt is
`~/benchmarks/model-arms-20261201/embed-skill-venus-embedding-0.6b-vllm-boot2/`. Against the base
arm's 2026-11-07 cells (C1 41.2 · C2 59.6 · C5 141.4 · C10 198.7) this is within about 8%
rung-for-rung, but the comparison is cross-window and the base cells are the pre-2026-11-08
uninstrumented baseline, so only the within-ladder shape is directly comparable.

*2026-12-01 checkpoint census (lane **embed**):* 595,776,512 params, F32 weights (2.38 GB), repo
2,394,589,855 B, 1,024-dimensional output, fine-tuned from `Qwen/Qwen3-Embedding-0.6B`,
Apache-2.0 (VERIFIED, API + card). The `qwen3` pooling architecture is already served by
`recipes/embed/qwen3-embedding-0.6b-vllm-b12x.yaml`, so this was a repo-id swap plus the lane's
`readiness.inference: false` handling; verdict **arm now** — frozen queue row
`embed-skill-venus-0.6b`.

## Ports and the `:8010` collision

`beegfs-mgmtd` holds `*:8010` on `.30` (measured 2026-10-30), so a recipe pinned to 8010 can
never bind there. Two boots of `mistral-multimodal-embed-1b-transformers` failed on 2026-12-06
(08:55 and 09:53 ET) with `port conflict(s): node-30:8010 host_socket`; the arm is not reliably
bootable while placement can land on `.30`. That recipe now pins **8013**, verified
not-listening on all six nodes by `ss -ltn` on 2026-12-07 (`.30` also holds 8003/8005/8008/8384;
`.31`–`.35` hold 8003 only). The other vLLM arms still default to 8010 (the 8B encoder to 8012)
and remain `.30`-blocked; `tools/run-arm.sh` refuses that node with `rc=7` rather than launching
into `EADDRINUSE`, and parses `port:` from the recipe so a repin propagates without a tool change.

## Serving the encoder correctly (client contract)

The checkpoint ships `config_sentence_transformers.json` with
`prompts {"default": "Represent the user's input."}` — the instruction the encoder was
trained with. vLLM loads that file and logs `Loaded prompt prefixes for input_type:
['default']`, but it applies the prefix **only** on the Cohere `/v2/embed` path, and only
when the request sets `input_type`. A plain `POST /v1/embeddings {"input": "..."}` body
resolves to `EmbeddingCompletionRequest`, which reaches the base pooling path: no task
prefix and no chat template. It returns vectors — computed from a prompt the model was
never trained on. **A 200-OK carrying a 2048-dim vector is therefore not evidence of a
correct embed.**

Two caller forms are supported by these recipes as written:

1. **chat form** — `{"input": [{"role": "system", "content": "Represent the user's input."},
   {"role": "user", "content": "..."}], "encoding_format": "float"}`
   applies the model's ChatML template; matches Qwen's published vLLM example. `input` is a
   **list of messages**, not `{"messages": [...]}` — the pinned vLLM's
   `EmbeddingChatInputRequest` declares `input: list[ChatCompletionMessageParam]` and rejects
   the nested form with a 400 listing every `EmbeddingCompletionRequest` alternative
   (`tools/pooling-bench.py`, `build_embed_request`).
2. **`POST /v2/embed`** with `{"texts": [...], "input_type": "default"}`
   makes vLLM prepend the checkpoint's own instruction for you.

The two are **not** byte-identical prompts (system message vs prefix); pick one after
comparing retrieval quality, not before. Pair the choice with a smoke test against the
endpoint you actually serve — [`tools/pooling-bench.py`](../../tools/pooling-bench.py)
checks dimension, distinct-inputs, and repeat-stability, not just the status line.

**Measuring the lane is a separate contract from serving it.** No standard benchmark profile
can measure a pooling engine: against one, `llama-benchy` fails its first task
(`Warmup failed: HTTP 404`, exit 1) and the run ends as `Error: Benchmark incomplete` —
measured 2026-10-15 on the installed stack (sparkrun 0.4.0, llama-benchy 0.4.0), so a
`concurrency-ladder.yaml` run against this lane is an error and never a number
(`tools/README.md` §pooling-bench.py). The lane's `units/s` numbers
(`attic/embed/AGENTS.md`) come from `tools/pooling-bench.py` at named concurrency points —
the C1/C4/C8/C16/C32 sweep at `--requests 100 --input-tokens 256 --mode embed-v1-chat`
(`.scratch/embed/csweep8b-order1-c*.json`). The same instrument is now reachable as a
sparkrun framework, `framework: pooling-bench` via
[`plugins/pooling_bench_framework.py`](../../plugins/pooling_bench_framework.py),
which is out-of-tree and registers once the clone's `plugins/` distribution is installed
into sparkrun (`tools/README.md` §plugins/).

## mistral-multimodal-embed-1b-transformers

Measured 2026-12-06 on one DGX Spark (GB10, TP=1), revision `bfdaf7bd6fd65a1c3c5cbb3cecf884ce153751ff`: 1024-d `/v1/embeddings`, 0 failed requests, TTR 35.8 s, clean OOM. Cells are 32-unit micro-cells — C1 41.8 units/s, C4 277.3 units/s (8 requests per cell; 0.77 s / 0.12 s) — not a C1/C2/C5/C10 ladder, so they are not comparable rung-for-rung with the 100-request sweeps above. The root table's "Units are requests/s" note needs an amendment for this row: this receipt's units are per-input (32 units over 8 requests, 4 inputs per request), so 41.8 is inputs/s, not requests/s. Served by the custom transformers/mod server (`recipes/rag/mods/mistral-multimodal-embed-server`), not vLLM's pooling runner; the receipt records no quality pass (distinct-input, repeat-stability, retrieval) and no image-input check, so 👀 is the model's documented capability, not a verified path. Two earlier boots failed preflight the same day; the third is the receipt above.

*2026-12-01 checkpoint census (lane **embed**):* 1,241,620,225 params (vision tower 409M,
spatio-temporal encoder 50M, text tower 783M); one 2.48 GB safetensors; repo 2,500,481,719 B;
1,024-dimensional shared space, no fixed text limit (131k-entry tokenizer). Apache-2.0, ungated
(VERIFIED, API/config/card). Model type `mistral_contrastive` with custom `modeling_*.py` — no
vLLM, SGLang, or TEI path; the card tests transformers 4.57–5.23. Fit: 2.33 GiB on one node; lane
**embed**, as a `*-transformers-script` arm with `readiness.inference: false`. Verdict **needs a
build** — a transformers script arm, no image work (frozen queue row
`embed-mistral-multimodal-embed-1b`).

## Reranker recipes

Multimodal cross-encoder rerankers (Qwen3-VL family), served with vLLM on a single
DGX Spark (GB10, 128 GB unified memory, TP=1).

Both ship on `ghcr.io/spark-arena/dgx-vllm-eugr-nightly-b12x@sha256:cf5a2a5324af897e1b576eecb3018331d2df0fad2285d61d4b109743be6434d8`, one node, TP=1,
`attention_backend: b12x` (`block_size: 128`), `max_model_len: 8192`,
`max_num_batched_tokens: 8192`, `max_num_seqs: 32`, `dtype: bfloat16`, and the mods
`mods/pip-install-orjson` +
`mods/provide-qwen3-vl-rerank-template`. Both are pooling engines: they
serve score/rerank endpoints, not chat — read
[Pooling endpoints](#pooling-endpoints--the-client-contract) before writing a client.

**Knob rationale** (moved out of the recipe YAML 2026-10-14):

- `max_model_len: 8192` bounds the worst-case (query, document) pair — the trained context is
  32k, but every pair pays the template + instruction overhead; raise with `-o` for long
  documents.
- `dtype: bfloat16` is explicit: `config.json` declares bfloat16 at the top level but float32
  inside `text_config`, so the value says what we mean rather than trusting dtype resolution.
- `block_size: 128` is required by b12x (which aborts at cache-config time unless it is 64 or
  128; vLLM's default is 16); 128 is `_B12X_PREFERRED_PAGE_SIZE` at the pinned commit.
- `convert: classify` is written down explicitly so a default-table change cannot quietly turn
  the recipe into a different pooling task — the launch then fails loudly instead.
- `limit_mm_per_prompt` is a folded, embedded-quoted JSON so it survives as ONE shell word.

### `qwen3-vl-reranker-2b-vllm-b12x`

- **repo id:** [`Qwen/Qwen3-VL-Reranker-2B`] — 2B params, bf16.
- **size / memory:** `gpu_memory_utilization: 0.30`, port **8011**. Colocates with the
  2B encoder (`0.25`): 0.30 + 0.25 = **0.55 of 121 GB (~66 GB)**, leaving ~54 GB for the
  OS and the page cache that feeds safetensors reads. vLLM's `--gpu-memory-utilization`
  is an **absolute** device cap, so the two engines' caps must SUM — raising one without
  lowering the other risks a startup `ValueError` in whichever engine launches second.
- **CPU:** `cpu_mask: 15-19` (the reranker's half of the GB10 fast cluster; the colocated
  encoder owns 5-9). Solo: `-o cpu_mask=5-9,15-19`.
- **TP / load:** `tensor_parallel: 1`, `load_format: instanttensor`.
- **flags:** 🚀🌲👀🔃🤏 (`fast, lcg_favorite, vision, reranking, smol`).
- **pooling caveat:** cross-encoder — the recipe pins `convert: classify` with the
  `Qwen3VLForSequenceClassification` / `classifier_from_token: ["no","yes"]` override;
  readiness is port + `/health` only.
- **Solo ladder (2026-10-26, spares-lane, `.30`, first boot under `tools/boot-watchdog.py`):** the
  reranker's half alone (no encoder co-resident) scores **C1 106.7 · C4 525.8 units/s** (10
  docs/query, 128-token docs, 32/32 ok; p50 97.0/71.0 ms), with the intended cross-encoder
  asymmetry (0.688) and an exact rank fixture (0.996/0.646/0.216) — the cells the shipped 119.29
  C8 figure does not cover. Receipt `~/benchmarks/spares-20261026/qwen3vl-rerank-2b-solo/RECEIPT.md`.
- **Campaign ladder (2026-11-03, tp12, `.35`):** **C1 71.70 · C2 79.72 · C5 82.88 · C10 83.18
  units/s** (10 docs/query, 256-token documents, 100 requests = 1,000 scored documents per cell;
  100/100 ok at every cell, p50 137.5 / 252.5 / 605.1 / 1,148.4 ms) — house: n/a (pooling lane,
  the chat suite cannot address `/v1/rerank`). Receipt
  `~/benchmarks/tp12-20261103/qwen3-vl-reranker-2b-vllm-b12x/` (`ladder.json`, `house.log`).
- **license:** Apache-2.0 (`Qwen/Qwen3-VL-Reranker-2B` card).

### `qwen3-vl-reranker-8b-vllm-b12x`

- **repo id:** [`Qwen/Qwen3-VL-Reranker-8B`] — 8B params, bf16. The quality tier.
- **size / memory:** `gpu_memory_utilization: 0.30`, port **8015** — outside the shipped
  8010/8011/8012 plan, so this never shadows the 2B reranker; the two are alternatives,
  not co-residents. Colocates with the 8B AWQ encoder: **65.03 GiB of 121.69 GiB** at the
  shipped caps; the pair's throughput penalty is in the embedding sections above.
- **CPU:** `cpu_mask: 15-19`, as the 2B.
- **TP / load:** `tensor_parallel: 1`, `load_format: auto`.
- **flags:** 🌲👀🔃🤏 (`lcg_favorite, vision, reranking, smol`) — **not** `fast`,
  deliberately: 28.76 units/s solo against the 2B's 119.29 on the same traffic shape
  (C8, 10 docs/query, 128 tokens/document), ~4× slower per scored document.
- **pooling caveat:** same as the 2B (cross-encoder, `convert: classify`, port + `/health`).
- **residency (owner decision 2026-10-15):** stays **shipped** as the deliberate quality tier —
  the ~4× per-scored-document cost against the 2B is the accepted trade-off, not a defect. The
  checkpoint is **not** pre-cached: the first launch cold-fetches ~16 GB/node, taken as a
  cold-fetch cost rather than a residency. Closed by this decision; reopen only with new data.
- **license:** Apache-2.0 (`Qwen/Qwen3-VL-Reranker-8B` card).

## Pooling endpoints — the client contract

These recipes serve a **cross-encoder**, and getting that wrong is silent.

- **`/v1/score`** (and `/rerank`, `/v1/rerank`, `/v2/rerank`) is what these engines answer.
  There is no chat endpoint, so both recipes set `readiness: inference: false` (port +
  `/health` only) — the default chat-completion probe can only time out and `sparkrun run`
  would exit 1 on a healthy server.
- **`--convert auto` is a trap.** The shipped `architectures` is the base generative class,
  so vLLM's resolver falls through to its pooling catch-all and serves the checkpoint as a
  generic LAST-pooling *embedding* model: `/v1/score` then answers as a **bi-encoder**
  (SCORE_TYPE_MAP: embed → bi-encoder, classify → cross-encoder) with wrong scores, HTTP
  200, no warning. The recipe rewrites the arch to `Qwen3VLForSequenceClassification`,
  seeds the 2-way-softmax classifier from the `"no"`/`"yes"` token logits (exactly the
  `hf_overrides` the Qwen model card publishes, reaching vLLM through the `{hf_overrides}`
  placeholder), and writes `convert: classify` down explicitly so a default-table change
  fails loudly instead of quietly serving a different pooling task. Launch-log check: vLLM
  prints `Resolved architecture: ...` and must **not** print
  ``Resolved `--convert auto` to `--convert embed` ``.
- **Chat template.** `reranker_chat_template` is published by
  `recipes/rag/mods/provide-qwen3-vl-rerank-template` before the serve line runs; the checkpoint's own
  `chat_template.jinja` has no `query`/`document` role handling and would silently score an
  empty pair. The mod resolves its output dir as
  `${MOD_CACHEDIR:-${XDG_CACHE_HOME:-/cache/runtime}}`, and a mod cannot export variables
  into the serve command — so if you set `MOD_CACHEDIR` elsewhere you **must** override the
  recipe path to match, or vLLM quietly falls back to the checkpoint's wrong template.
  Relocating via `runtime_cache:` in sparkrun config keeps the two aligned automatically.
- **Retrieve/score a pair** with the served template; the full derivation of this contract,
  the knob rationale, and the pre-split evidence docs are in
  [`../../attic/rerank/AGENTS.md`](../../attic/rerank/AGENTS.md).

**Measuring it is a separate contract — and no standard profile can do it.** Pointed at a
pooling endpoint, `llama-benchy` fails its first task (`Warmup failed: HTTP 404`, exit 1) and
sparkrun ends the run as `Error: Benchmark incomplete` — measured 2026-10-15 on the installed
stack (sparkrun 0.4.0, llama-benchy 0.4.0), so a `benchmarking/*.yaml` profile against these
recipes is an error, never a number (`tools/README.md` §pooling-bench.py). The 2B's **119.29**
and the 8B's **28.76** units/s quoted above are `units / wall_seconds` from
`tools/pooling-bench.py` runs at the shape those rows name — C8, 10 docs/query, 128
tokens/document — specifically `.scratch/embed/solo-rr34-c8.json` (1000 units / 8.383 s) and
`.scratch/embed/ctrl-8b-rerank-solo.json` (500 units / 17.383 s), not from a
`benchmarking/*.yaml` profile. The same instrument is now reachable from `sparkrun` itself as
`framework: pooling-bench` with `kind: rerank` and `docs_per_query`, via
[`plugins/pooling_bench_framework.py`](../../plugins/pooling_bench_framework.py)
(an out-of-tree plugin: it registers once the clone's `plugins/` distribution is installed
into sparkrun — `tools/README.md` §plugins/).

## Attic index

`attic/embed/` and `attic/rerank/` hold the lanes' research records — every fact that is not
part of a shipped recipe's contract, so the sections above can stay about serving.

| file | what it holds / question it answers |
|---|---|
| [`attic/embed/AGENTS.md`](../../attic/embed/AGENTS.md) | Measured performance and colocation numbers (2B-pair and 8B+8B throughput penalties, the 3,900 tok/s prefill bound), the b12x block-size hardware receipt, the `cpu_mask` / `convert` / `limit_mm_per_prompt` knob rationale, negative results, the guard-suite map, and the retired 8B BF16 tier (measured, never shipped; retired 2026-10-18) with its receipt. |
| [`attic/rerank/AGENTS.md`](../../attic/rerank/AGENTS.md) | the retired lane material from the former rerank README (2026-10-14): cross-lane colocation facts, the full "serving the reranker correctly" rationale (`--convert auto` / arch derivation / `_CONFIG_REGISTRY` / `MOD_CACHEDIR`), deliberate omissions (`--async-scheduling`, `cpu_mask` big.LITTLE map, no flag-map entries), `dtype` and `max_model_len` rationale, the b12x `--block-size` receipt, the 8B quality-tier measurement and port/alternatives note, the evidence docs, and the guard-suite pointer |

<!-- Links -->
[Qwen/Qwen3-VL-Reranker-2B]: https://huggingface.co/Qwen/Qwen3-VL-Reranker-2B
[Qwen/Qwen3-VL-Reranker-8B]: https://huggingface.co/Qwen/Qwen3-VL-Reranker-8B
