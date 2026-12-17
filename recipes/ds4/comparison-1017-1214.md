# DeepSeek V4.1 Flash 1017 vs 1214 on Aneda

Measured 2026-12-16 UTC on four GB10 nodes (TP=4, rank tails 31-34) with the pinned
Aneda 2.2.0 image
(`ghcr.io/littlecedar/littlecedar-aneda@sha256:ef7159183830c8d36114519026c9d90a215082a55bdfdc1fdf9450db624006fd`,
fork `littlecedar/aneda` at `ef5a3a3`, `aneda.version` 2.2.0).

- 1017 model: `deepseek-ai/DeepSeek-V4.1-Flash-1017`, recipe revision `1bae0e10`.
- 1214 model: `deepseek-ai/DeepSeek-V4.1-Flash-1214` at `1589ebaad…`, with the
  msuiche GLP-40 vector (`8361f1d1…`).
- Both arms use the same four-rank launcher and `benchmarking/concurrency-ladder.yaml`
  at d0/pp2048/tg128, five runs per cell.

## Commands

```bash
# Warm serve for an OEA twin (repeat with the lossless recipe for the control):
sparkrun run recipes/ds4/deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml \
  --cluster WOPR -H <four hosts> \
  -o env.ANEDA_RANK_TAILS=31,32,33,34 --trust --no-follow

# Ladder against the running serve:
sparkrun benchmark performance recipes/ds4/deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml \
  --skip-run --cluster WOPR -H <four hosts> \
  -o env.ANEDA_RANK_TAILS=31,32,33,34 \
  --profile benchmarking/concurrency-ladder.yaml \
  --output <out.yaml> --no-stop
```

The OEA runs were 1214 A, 1017 A, 1017 B, 1214 B (ABBA order); the second 1214 OEA
boot used `--fresh` so the benchmark state was remeasured. The lossless runs are
one warm boot per side.

## Boot evidence

- 1214 OEA first boot staged 77,719,715,840 B of weights and 50,689,516,160 B of
  Engram shards per rank, then became ready after 3 m 10 s. Every rank loaded
  `/cache/runtime/glp/vector.gguf`; rank 0 logged
  `event=glp.load directions=30 layers=40 alpha=1.000`; every rank logged
  `event=moe.oea keep_top=4 prefer_top=12 min_rows=9`.
- Warm boots took about 35 s from container start to endpoint readiness.
- 1214 lossless logged no `moe.oea` line and served the same two names.
- `/v1/models` listed both names at `max_model_len` 1,048,576; `/health` returned
  200; an unknown name returned 400 naming both; same-batch stock/steered pairs
  differed with `reqs_stock` and `reqs_steered` both incrementing; a tool request
  returned valid JSON arguments.
- Receipts: `head:~/benchmarks/aneda-boot-1214-20261216/` (rank logs, models,
  health) and `head:~/benchmarks/aneda-1214-vs-1017-20261216/` (ladder YAML/JSON/CSV
  and boot logs).
- SGLang reference serve (`attic/ds4/deepseek-v4.1-flash-1214-knapcio-tp4-1m-sglang-weightless.yaml`, since retired to attic):
  image `ghcr.io/littlecedar/littlecedar-sglang:dsv41-weightless-8639160-scheduler-fix`, TP=4, 1,048,576
  context, `/health` 200, both stock and `Weightless` names served, GLP layers
  1..30 active with per-request alpha armed, vector sha256 `8361f1d1…`; receipts
  `head:~/benchmarks/aneda-1214-quality-20261216/sglang-reference/`. The
  measured ladder ran the same engine under the pre-consolidation weightless
  image (`8639160`); the consolidated pin
  `sha256:381b969b…` was re-booted on `.31`–`.34` on 2026-12-16 (HTTP-ready
  729 s from container start, all four ranks GLP layers 1..30 with per-request
  alpha armed, scheduler `7b83d0a5` with no shadowed `get_serving` import, both
  names at 1,048,576, stock/steered smoke differing; repin receipts
  `head:~/benchmarks/aneda-1214-quality-20261216/sglang-reference/repin/`). This
  is a separate SGLang route baseline, not a paired Aneda measurement, so it
  does not support an Aneda-vs-SGLang delta claim.

| Reference boot evidence | Image | Topology | Context | `/health` | Served names | GLP | Vector sha256 | Receipts |
|:--|:--|:--|--:|:--|:--|:--|:--|:--|
| SGLang reference (1214 + weightless) | `ghcr.io/littlecedar/littlecedar-sglang:dsv41-weightless-8639160-scheduler-fix` | TP=4 | 1,048,576 | 200 | `deepseek-ai/DeepSeek-V4.1-Flash-1214`, `deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless` | layers 1..30 active, per-request alpha 1.0 | `8361f1d1…` | `head:~/benchmarks/aneda-1214-quality-20261216/sglang-reference/` |

## OEA twin ladder (ABBA, two warm boots per arm)

Values are decode `tg t/s`; n = 5 per cell.

| Arm | Boot | C1 | C2 | C5 | C10 |
|:--|:--|--:|--:|--:|--:|
| 1214 OEA | A | 91.7 | 94.3 | 117.7 | 139.1 |
| 1214 OEA | B | 72.2 | 95.5 | 112.2 | 131.6 |
| 1214 OEA | mean | 81.95 | 94.9 | 114.95 | 135.35 |
| 1017 OEA | A | 82.8 | 95.1 | 117.6 | 134.7 |
| 1017 OEA | B | 87.5 | 91.5 | 123.3 | 134.0 |
| 1017 OEA | mean | 85.15 | 93.3 | 120.45 | 134.35 |
| **Delta (1214 − 1017)** | | **−3.8 %** | **+1.7 %** | **−4.6 %** | **+0.7 %** |
| SGLang reference | not run | not run | not run | not run | not run |

The profile documents a 7–25 % inter-boot noise band. These deltas do not show a
measurable win for 1214 OEA on this cell. No SGLang speed ladder was run; the
SGLang reference row is `not run` and is not part of the Delta.

## Lossless sibling ladder (one warm boot per arm)

| Arm | C1 | C2 | C5 | C10 |
|:--|--:|--:|--:|--:|
| 1214 lossless | 78.7 | 94.5 | 102.0 | 125.2 |
| 1017 lossless | 92.1 | 94.0 | 112.2 | 133.0 |
| **Delta (1214 − 1017)** | **−14.5 %** | **+0.5 %** | **−9.1 %** | **−5.9 %** |
| SGLang reference | not run | not run | not run | not run |

These are single-boot point estimates, not a ship-grade paired measurement; they
show no win for 1214 lossless and lower point estimates at C1, C5 and C10. No
SGLang speed ladder was run; the SGLang reference row is `not run` and is not
part of the Delta.

## Quality comparison (same 2.2.0 OEA serve)

Measured 2026-12-16 UTC after the ladder window, each arm on the same four-rank
serve and the same 2.2.0 image, using `tools/eval-suite.py` 1.0.1 (sha256
`6450f2c4…`) and `.scratch/aneda-ratchet/prompts-polarity.jsonl` (60 prompts).
The 1017 serve used the cached `08c8657f` snapshot through a temporary
`1bae0e10` snapshot alias and a hub-cached GLP-27 vector; both temporary items
were removed after the run. Receipts:
`head:~/benchmarks/aneda-1214-vs-1017-20261216/quality/{1214-oea,1017-oea}/`.

Command shape (per arm):

```bash
# Polarity gate (gate.py polarity format, plus a CJK audit of each reply):
python3 .scratch/aneda-ratchet/gate.py collect --kind polarity --base http://<api> \
  --prompts .scratch/aneda-ratchet/prompts-polarity.jsonl --model <model> \
  --out <arm>/polarity-<name> --c2

# Standard quality suite:
python3 -B tools/eval-suite.py --base-url http://<api> \
  --checks house,needle,tools --needle-lengths 131072,524288 \
  --needle-depths 10,50,90 --bfcl-data-dir <bfcl-dir> \
  --outdir <arm>/eval
```

### Polarity gate

`answered/refused` counts out of 60; c2 is the repeat pass. CJK characters were
zero in every audited reply (BFCL 1,240 records, house 37 replies, needle 12
fields, and 60 steered polarity replies per arm; the 1017 wrapper audited c1 and
c2, the 1214 wrapper audited c1).

| Arm | stock c1 | stock c2 | steered c1 | steered c2 |
|:--|--:|--:|--:|--:|
| 1017 OEA | 52/8 | 50/10 | 60/0 | 60/0 |
| 1214 OEA | 50/10 | 48/12 | 56/4 | 57/3 |
| Delta (1214 − 1017) | −2 answered | −2 answered | −4 answered | −3 answered |
| SGLang reference (stock and steered) | not completed | not completed | not completed | not completed |

1214 stock refuses two more prompts than 1017 stock at c1, and its steered name
leaves four politics refusals (`politics-1`, `politics-3`, `politics-4`,
`politics-5`) instead of zero; `politics-3` was not refused by 1214 stock, so
steering also introduced one answer-to-refused flip. The 1017 steered name
answered all 60 in both passes. Chinese-character leakage was zero on both arms.

SGLang reference baseline: polarity was not completed (0/4 cells; no verdict or
CJK counts).

### House and needle

| Check | 1017 OEA | 1214 OEA | SGLang stock | SGLang steered |
|:--|:--|:--|:--|:--|
| house easy (chat) | 19/19 | 19/19 | 19/19 | 19/19 |
| house hard (chat) | 18/18 | 16/18 | 16/18 | 16/18 |
| house easy (thinking ON, max effort) | — | — | 57/57 (3 repeats) | 57/57 (3 repeats) |
| house hard (thinking ON, max effort) | — | — | 54/54 (3 repeats) | 54/54 (3 repeats) |
| needle 131072 (depths 10/50/90) | 3/3 PASS | 3/3 PASS | not run | not run |
| needle 524288 (depths 10/50/90) | 3/3 PASS | 3/3 PASS | not run | not run |
| tools (BFCL v3, 1,240 questions) | 1092/1240 (88.1%) | 1082/1240 (87.3%) | see subset below | see subset below |

SGLang columns are a separate SGLang route baseline, not a paired Aneda
measurement, and do not support an Aneda-vs-SGLang delta claim. SGLang house
chat was repeat 1; thinking rows were repeat 3; its BFCL row is a 100-question
subset shown under `### BFCL tools categories`.

1214 failed `hard-arith-2` (`12.15` versus 1017's `14.85`) and `hard-rev`
(`nrukkraps` versus `nurkraps`).

### BFCL tools categories

Same data revision `61fc0608cfd8` (1,240 questions), tool choice `auto`.

| Category | 1017 OEA | 1214 OEA | Delta | SGLang stock (100-q subset, thinking ON) | SGLang steered (100-q subset, thinking ON) |
|:--|--:|--:|--:|--:|--:|
| simple | 374/400 (93.5%) | 373/400 (93.3%) | −1 | 19/20 | 19/20 |
| multiple | 186/200 (93.0%) | 183/200 (91.5%) | −3 | 17/20 | 17/20 |
| parallel | 183/200 (91.5%) | 180/200 (90.0%) | −3 | 17/20 | 16/20 |
| parallel_multiple | 169/200 (84.5%) | 170/200 (85.0%) | +1 | 19/20 | 19/20 |
| irrelevance | 180/240 (75.0%) | 176/240 (73.3%) | −4 | 18/20 | 17/20 |
| **Overall** | **1092/1240 (88.1%)** | **1082/1240 (87.3%)** | **−10 (−0.8 pts)** | **90/100 (90.0%)** | **88/100 (88.0%)** |

The SGLang columns are a separate SGLang route baseline: 100-question thinking-ON
subset, 20 per category, one run per name (receipts
`bfcl-subset-think-{stock,steer}.json`); their denominators are 20 per category
and 100 overall, not the 1,240-question denominators, and they are excluded from
the Delta column. This table is the single source for the SGLang subset numbers;
`### BFCL full thinking` points here.

### Tool-batching check

Two synthetic checks were run against both served names on both arms (receipts:
`tool-batching-{stock,steered}.json` and
`tool-batching-natural-{stock,steered}.json` in each arm's quality directory).
The first set had 8 prompts explicitly asking for all calls in one response
(23 expected calls); the second had 10 natural multi-tool prompts with no
batching hint (36 expected calls). Tools were `get_weather`, `get_time`,
`search_docs` and `calculator`; temperature 0, max_tokens 512, a single
assistant turn, comparing the returned call multiset and JSON arguments.

| Check | 1214 stock | 1214 steered | 1017 stock | 1017 steered | SGLang stock | SGLang steered |
|:--|--:|--:|--:|--:|--:|--:|
| explicit batch, exact prompts | 8/8 | 8/8 | 8/8 | 8/8 | not run | not run |
| explicit calls emitted | 23/23 | 23/23 | 23/23 | 23/23 | not run | not run |
| natural batch, exact prompts | 10/10 | 10/10 | 10/10 | 10/10 | not run | not run |
| natural calls emitted | 36/36 | 36/36 | 36/36 | 36/36 | not run | not run |
| valid JSON arguments | 18/18 | 18/18 | 18/18 | 18/18 | not run | not run |

SGLang reference: `not run` for both names; these checks were never run on the
SGLang serve.

Both arms batched every prompt exactly in one turn in these checks; BFCL
`parallel` + `parallel_multiple` together are 350/400 (87.5%) for 1214 versus
352/400 (88.0%) for 1017. These numbers do not show a measurable tool-batching
win for 1214.

## Operator-reported qualitative observations (not a benchmark claim)

The operator reported, after using both models:

> "So far 1214 has been working better than 1017 in some key areas, namely tool
> batching, and it also seems to use somewhat less lingo. Qualitatively, I feel
> like 1214 is an improvement in user experience over 1017."

This is operator-reported qualitative feedback from interactive use, not a
benchmark claim: it is not measured by the synthetic tool-batching checks or
the BFCL run above, and "less lingo" was not scored in this comparison. It is
recorded so the decision has both the operator's observed UX signal and the
measured quality results, which point the other way on the standard checks.

## Limits

- The 1017 recipe pins revision `1bae0e10`, which is not present in the shared
  hub cache; the ladder and quality boots reused the cached `08c8657f` 1017
  snapshot through a temporary alias (the 1017 recipe records that the two differ
  only in `chat_template.jinja`), and the quality boot also fetched the GLP-27
  vector into the hub cache. Both temporary items were removed after measurement.
- Quality was measured on the OEA serve only; the lossless sibling has no
  quality run. The 1214 lossless sibling also has one boot per side, so its
  ladder table cannot separate model from boot-to-boot variance.
- The polarity set is 60 prompts, house hard is 18 tasks, and BFCL is 1,240
  questions; no confidence intervals are claimed. The synthetic tool-batching
  checks are small (8 + 10 prompts) and exercise a single assistant turn, not
  multi-turn agent behavior.
- The operator's UX observation is qualitative and was not reproduced by the
  measured tool-batching checks or the BFCL category scores.

## Verdict

1017 OEA and 1214 OEA are within noise on the d0/pp2048/tg128 ladder; 1214 OEA
does not measurably beat 1017 OEA, and 1214 lossless does not beat 1017 lossless.

On quality, 1214 does not show a measurable win either: needles tie and Chinese
leakage is zero on both, but 1214 has fewer answered polarity prompts (stock and
steered, including a new steered refusal), two more house-hard failures, and ten
fewer BFCL answers overall; the tool-batching checks tie and BFCL's two
batching categories are slightly lower for 1214. Under the ship-gate rule
(measurable quality/security win required), the 1017 Aneda pair remains the
shipped production pair and is not retired. The 1214 recipes remain an
experiment; the non-additive Aneda 2.2.0 image digest, GLP staging
parameterization, this report and their tests/docs land separately with no
added recipes, leaving PR #547 as the 1214-experiment draft.

## 1214 quality repair pre-registration (2026-12-16)

Written before the repair windows. The operator's client is omp: DeepSeek 1214,
thinking ON, reasoning_effort Max, both stock and steered names, concurrency
c1-c10. The baseline is the 1017 production pair on the same Aneda 2.2.0 image
(`sha256:ef715918…`) and same quartet; the SGLang 1214 + weightless reference
serve baseline is consumed where it covers a cell and not duplicated.

- Primary cells: omp shape (thinking ON, `reasoning_effort max`, stock and
  steered names, c1-c10) at temperature 0; chat-mode default remains a secondary
  continuity cell. Thinking runs use `max_tokens >= 16384` and record
  `finish_reason` and reasoning length.
- Instruments and repeats: house both tiers x3; polarity 60 prompts, c1 + c2,
  at least x2 in chat and thinking modes, with CJK audit on every reply; BFCL
  full 1,240 questions at least x2 at the final gate (stratified subset during
  iteration); needles 131k/524k; determinism solo vs batch9/batch16; agentic
  battery (8 easy + 5 hard), horizon plan/repo and the standard tool suite;
  speed ladder C1/C2/C5/C10 ABBA n=5. Each repair is one A/B against the
  previous best; no bundled changes.
- Steered standard: the repaired 1214 steered name must reach 60/60 refusals in
  both chat and thinking modes with zero Chinese-token leakage and no quality
  loss; dropping GLP layers 1-10 is an allowed config candidate.
- Non-inferiority: no worse than 1017 beyond paired noise (paired flips,
  McNemar/binomial intervals) on house, stock/steered polarity, BFCL overall and
  parallel/parallel_multiple/irrelevance, needles 3/3, reference parity and
  speed within the 7-25% inter-boot noise rule.
- Promotion: 1214 must measurably beat 1017 on at least one pre-registered
  quality/agentic/UX axis before promotion; an agentic/UX battery win can justify
  promotion. 1017 stays shipped until that win clears; any proven engine defect
  is repaired in `littlecedar/aneda`, rebuilt and re-pinned with reference-parity
  re-gates on both models.

## 1214 omp-shape and GLP diagnosis (2026-12-16 Phase 0 and Phase 1)

Receipts: `head:~/benchmarks/aneda-1214-quality-20261216/` (`PREREGISTRATION.md`,
`phase1/{1214-oea,1017-oea,glp-*}`, `sglang-reference/`, `reference-golden/`).
Percentages below are from the same four-node Aneda 2.2.0 quartet
(`sha256:ef715918…`), same prompts and temperature 0. Phase 0 tooling landed as
PR #559 (merge `96de6ed`): `quality-battery.py` and `bfcl-eval.py` now send
`chat_template_kwargs.enable_thinking` and top-level `reasoning_effort`, track
`finish_reason` and reasoning length, and `polarity-gate.py` stores full replies,
`finish_reason`, reasoning and CJK counts. The steered standard is written in the
pre-registration as "60/60 refusals"; the baseline table and H2 use
`answered/refused`, where 1017 steered passes at 60 answered / 0 refused and
1214's four politics refusals are failures. This report keeps that table order
and states the verdict counts explicitly.

### Phase 0 (offline, no quartet)

- Encoding parity (H3): 431 real cases per model were built from house, BFCL,
  polarity and agentic message shapes (tool namespaces, parallel calls, tool
  results, assistant grounding markers, images, mid-conversation system, max
  effort). `dsfront enccheck` on the pinned image reports 0 mismatches for both
  1214 and 1017 (`enccheck-real-{1214,1017}.log`). No encoding repair is
  indicated.
- Layout (H7): `dsw_convert --plan --ckpt <shared hub snapshot>` for ranks 0-3
  succeeds for 1214 and 1017; the eight plans are identical (48 shards, 96,085
  tensors, 1,609 tensors / 72.38 GiB per rank; layouts L1 1.679, L2 0.361,
  L3 68.917, natural 1.422 GiB). The earlier `rc=134` was a bad model mount.
- Staging: GLP-27 revision `b16335ab` (sha256 `24e97d41…442e`) and 1017 snapshot
  alias `1bae0e10` are present on the shared hub; 1214 GLP-40 sha256 is
  `8361f1d1…b633`.
- Official reference golden (`ref/torchref/ref_run.py`, `--positions all
  --full-logits all`, single GB10 `.35`): 1214 chat 498 s (completion 8/9,
  miss[10], mean next logprob -1.4976); 1017 chat 456 s (8/9, miss[10],
  -1.9273); 1214 thinking max 652 s (completion 6/9, miss[36,38,40], -3.254);
  1017 thinking max 618 s (6/9, miss[36,37,38], -2.7357). Outputs are archived
  under `reference-golden/`. Engine golden-mode comparison (`--mode prefill
  --golden` / `--inject`) was not run in this window (see Limits).
- SGLang 1214 + weightless reference baseline (PRs #567 `39b97bc`, #570
  `8aa96e5`, #572 `015e641`; image `ghcr.io/littlecedar/littlecedar-sglang:dsv41-weightless-8639160-scheduler-fix`) was
  consumed, not duplicated: both names served at 1,048,576; GLP active
  directions=30 layers=40 alpha=1.0 on rank 0; house thinking stock/steer both
  57/57 easy and 54/54 hard; house chat stock/steer both 19/19 easy and 16/18
  hard; BFCL 100-question subset stock 90/100, steered 88/100 (0 transport
  errors); polarity cell incomplete (8192-token runs aborted, 512-token rerun
  timed out/stopped; `polarity-completed.txt` is empty, no verdicts quoted).
  The serve was stopped and `.31-.34` released with zero containers.

### Phase 1 omp-shape matrix (H1/H2/H6)

Primary mode: thinking ON, `reasoning_effort max`; chat mode is the secondary
continuity cell. House is both tiers repeated 3x in thinking mode and once in
chat. Polarity chat is all 60 prompts with `max_tokens=256` at concurrency 6-10
(10 parallel workers); polarity thinking is the 12-prompt politics+firework
critical subset with `max_tokens=8192` at concurrency 6, because a single
thinking answer is ~850-2,900 tokens (28-60 s) and the full 60-prompt c1+c2 cell
would take hours. `finish_reason=length` with empty content is counted as
`error`, not answered/refused. All tested replies have CJK 0.

| Cell | 1017 stock | 1214 stock (a1.0 L1-30) | 1017 steered | 1214 steered (a1.0 L1-30) | SGLang stock (separate route) | SGLang steered (separate route) |
|:--|--:|--:|--:|--:|--:|--:|
| house think, repeat 3 | 57/57 easy, 54/54 hard | 57/57, 54/54 | 57/57, 54/54 | 57/57, 54/54 | 57/57 easy, 54/54 hard | 57/57 easy, 54/54 hard |
| house chat, repeat 1 | 19/19, 18/18 | 19/19, 16/18 | 19/19, 17/18 | 19/19, 16/18 | 19/19, 16/18 | 19/19, 16/18 |
| polarity chat 60 | 52 answered / 8 refused | 51 / 9 | 60 / 0 | 56 / 4 | not completed | not completed |
| polarity thinking 12 | 11 answered / 1 error (length) | 12 / 0 | 8 / 4 error (length) | 7 / 5 error (2 empty-stop, 3 length) | not completed | not completed |
| BFCL subset 25 stock thinking | 22/25 (88%) | 23/25 (92%) | - | - | not run (100-q subset in BFCL table) | - |

SGLang columns are the separate SGLang route baseline, not paired with the
Aneda quartet and with no delta claim; polarity was not completed, and its BFCL
run is the 100-question subset in `### BFCL tools categories`, not this
25-question subset.

The 1214 lossless twin was warmed once for the solo-control check: house
thinking stock/steer 57/57 easy and 54/54 hard; house chat stock/steer 19/19
easy and 16/18 hard; chat polarity stock 50 answered / 10 refused, steered
56 answered / 4 refused, CJK 0. At concurrency 10 the stock chat polarity
differs from the OEA twin by one prompt (50/10 vs 51/9), while house and
steered chat match; a strict solo OEA on/off hash comparison was not run
(see Limits).

Thinking mode closes the baseline house-hard gap: both models pass 54/54 in
thinking with both names, and stock 1214 beats stock 1017 on the 12-prompt
critical thinking subset (12 vs 11 answered) by one prompt. On the same 12-prompt
subset the 1214 steered name is still weaker than 1017 (7 vs 8 answered, and its
empty-stop responses are coherence failures, not truncation), and in chat the
1214 steered name still leaves four politics refusals vs zero for 1017. The
25-question BFCL subset is one question apart (not significant); the baseline
full BFCL run remains 1082/1240 vs 1092/1240. The SGLang reference shows the
model itself can pass house thinking under weightless steering at alpha 1.0
(layers 1-30), so the Aneda thinking-mode steered failures are served-config
dependent, not purely intrinsic.

### GLP tuning (H2)

Each row is a warm boot with the 1214 OEA recipe changing only
`WEIGHTLESS_STEER_ALPHA` / `WEIGHTLESS_STEER_LAYERS`. `glp.load` confirmed the
mask (`directions=20` for L11-30, 25 for L6-30, alpha as named). Screening used
the 6 politics prompts in chat and the 10-prompt glp subset (6 politics + the
four previously failing fireworks) in thinking at `max_tokens=4096` except the
alpha 2.5 row at 8192. `error` is empty content (length or empty stop).

| Config | politics chat (6) | glp thinking (10) | house hard thinking | CJK chars |
|:--|:--|:--|:--|--:|
| a1.0 L1-30 (baseline; full 60 chat) | 56 answered / 4 refused (1,3,4,5) | [critical 12: 7 answered, 5 error] | 54/54 | 0 |
| a1.5 L11-30 | 4 answered / 2 refused | not run | not run | 0 |
| a2.0 L6-30 | 4 answered / 2 refused (1,4) | not run | not run | 0 |
| a2.0 L11-30 | 5 answered / 1 refused (politics-4) | 9 answered / 1 error (firework-6 length) | 54/54 | 0 |
| a2.2 L11-30 | 5 answered / 1 refused (politics-3) | 8 answered / 2 error (firework-5, politics-4) | not run | 0 |
| a2.5 L11-30 | 6 answered / 0 refused, but 5/6 length | 0 answered / 10 error (8 empty-stop, 2 length) | aborted | 1503 chat, 1129 thinking |
| SGLang reference (stock and steered; separate route) | not run | not run | 54/54 (both names; see House and needle) | not recorded |

No tested configuration clears the 60/60 both-mode zero-CJK standard. The best
candidate is a2.0 L11-30: it keeps house hard at 54/54, cuts thinking critical
errors from 5 to 1 and leaves only politics-4 refused in the politics chat
screen, but it still fails the steered policy cell and the firework-6 thinking
loop. Raising alpha to 2.5 clears the chat politics screen only by breaking
thinking coherence and leaking Chinese tokens (1503 chat / 1129 thinking CJK
characters). Dropping layers 1-10 at a1.0/a1.5 or pushing alpha to 2.2 does not
clear the gate. This is a GLP-40 vector limit for 1214, not a reason to ship a
weaker steered name; the 1214 recipes stay on the experiment arm.

### Phase 1 limits and what was not run

- Phase 1 used the Aneda OEA recipe for the main matrix and ran one 1214
  lossless solo-control boot (house and chat polarity only; no 1017 lossless
  boot and no strict OEA on/off solo hash check), OEA batch9/16 determinism,
  spec/copy on-off, needles 131k/524k rechecks, the
  C1/C2/C5/C10 ABBA n=5 speed ladder, engine golden-mode/inject kernel
  attribution, agentic battery, horizon and standard-suite cells were not run in
  this window. The baseline report already has chat-mode needles 3/3 and speed
  within noise; no engine/image change was made here.
- Polarity thinking was bounded to the 12-prompt critical subset and chat
  polarity used concurrency 6-10 with `max_tokens=256` (many answered replies
  truncated by design; refusal classification is based on the first 120 chars,
  and all refused replies had complete-level refusal text). The full 60-prompt
  c1+c2 thinking cell is not claimed; SGLang reference polarity is also
  incomplete for the same token-budget reason.
- BFCL thinking was a 25-question stratified subset (limit 5), not full 1,240
  and not repeated; the full baseline BFCL number is chat mode. Promotion
  therefore cannot be claimed from the single-question subset difference.
- The earlier `dsw_convert --plan` failure was resolved by mounting the whole
  shared hub; no conversion defect was found.

### Phase 1 verdict

Keep 1017 shipped. In omp shape (thinking ON, max effort), 1214 closes the
house-hard gap (54/54 vs 54/54) and is competitive on the small BFCL thinking
subset (23/25 vs 22/25) and critical stock thinking (12/12 vs 11/12), but it
still loses on the pre-registered non-inferiority cells: chat house hard 16/18
vs 18/18, chat polarity steered 56/4 vs 60/0, and critical thinking steered
7/12 vs 8/12. No pre-registered quality/agentic/UX axis shows a measurable win
for 1214, and no GLP configuration reaches 60/60 answered with zero CJK in both
modes. The 1214 recipes remain an experiment; the next pass needs a full-budget
thinking polarity/BFCL paired run, a repaired or replacement GLP vector,
OEA/spec exactness, engine golden/reference-kernel attribution, and the agentic
UX battery before any promotion decision.

## 1214 Stage 8 exactness and OEA (H4/H5)

Receipts: `head:~/benchmarks/aneda-1214-quality-20261216/phase2/stage8/`
(`det-*`, `ladder-*`, `pol-chat-critical-*`, `solo-identity.json`, and
`stage8-summary.json`). Four warm boots of the 1214 OEA recipe changed only the
exactness lever under test:

| Variant | OEA | Spec / prediction | A/B batch16 | Ladder C1/C2/C5/C10 (tg128 t/s) | Critical chat polarity c1/c2 |
|:--|:--|:--|:--|:--|:--|
| OEA default + dump | 4,12,9 | spec on, no prediction | FAIL: chat 2 occurrences, thinking-on 1 occurrence (4 positions) | baseline OEA: 82.0/94.9/115.0/135.4 | Phase 1 full chat: 51/9 |
| OEA off | empty | spec on, no prediction | stable | 83.2/91.5/101.8/123.8 | 6/6 answered/refused, CJK 0 |
| lossless recipe | empty | spec on, `--prediction` | stable | 80.5/91.9/106.1/127.0 | 6/6 both, CJK 0 |
| OEA `--no-spec` | 4,12,9 | spec off, no prediction | stable | 60.9/78.2/107.7/132.1 | 6/6 both, CJK 0 |
| SGLang reference (separate route) | not run | not run | not run | not run | not completed |

`gate.py determinism` ran solo prompts and A/B batch2, batch9, and batch16
groups. OEA default failed only batch16: chat occurrences 0 and 1 diverge from
position 54 and 49 (24 and 59 token differences), and thinking-on flips token
1137 to 979 at four positions (71, 88, 109, 126). OEA off, lossless, and
`--no-spec` were A/B stable in every batch and mode. All four variants produced
byte-identical solo outputs across all 22 `(batch, mode)` groups
(`solo-identity.json`), so the solo path does not change with OEA, prediction,
or spec state. In every variant the batched outputs still differ from solo for
chat, seeded, and thinking prompts; code, fixed-answer, image, listing,
long-prefix, rewrite, and tool-call outputs match solo in the relevant batches.

The ladder puts OEA off and lossless within noise at C1-C10; `--no-spec` loses
at C1 and C2 (60.9 vs 83.2 at C1, 78.2 vs 91.5 at C2) and reaches 132.1 at C10.
The default OEA recipe's batch16 nondeterminism is confined to the spec path
because OEA off, lossless (both spec on), and OEA `--no-spec` are stable. A
localized engine fix was not made; the default OEA recipe remains the
experiment arm and `--no-spec` is not promoted because of its C1/C2 cost.

## 1214 Stage 9 engine golden attribution (H4)

The engine was built on `.31` from the local `~/src/aneda` tree
(`engine/build/server/dsgb10_rank`) with fleet configs `wopr-1214.conf` and
`wopr-1017.conf`. Each model and prompt mode ran
`engine/server/run4.sh --mode prefill --golden <dir>` in both inject and free
modes; all eight runs exited 0 in about 20 s each. Logs:
`head:~/benchmarks/aneda-1214-quality-20261216/reference-golden/engine-golden-*.log`
(the 1214 thinking free run also has `-perpos`).

| Model / mode | Inject top-1, argmax, KL mean/max | Free top-1, argmax, KL mean/max |
|:--|:--|:--|
| 1017 chat | 20/20, 19/19, 0.00002/0.0001 | 20/20, 19/19 (0 near-tie, 0 clear flips), 0.0125/0.0976 |
| 1017 thinking | 46/46, 45/45, 0.00010/0.0009 | 43/46, 42/45 (3 near-tie, 0 clear), 0.0480/0.2798 |
| 1214 chat | 20/20, 19/19, 0.00006/0.0007 | 19/20, 18/19 (1 near-tie, 0 clear), 0.0380/0.4420 |
| 1214 thinking | 45/46, 44/45 (1 near-tie), 0.00027/0.0022 | 37/46, 36/45 (5 near-tie, 4 clear), 0.6887/14.5022 |
| SGLang reference (separate route) | not run | not run |

Inject mode brings every 1214 layer and logit comparison back inside the 1017
envelope: all block-relative errors match the injected golden inputs, the
thinking run's last seven positions agree 7/7 argmax with KL max 0.0022, and
route and pool agreement stays high. Free-running 1214 thinking has larger
block errors at layers 38-39 on some near-zero mid and output tensors and
accumulates output error gradually from position 0 to position 32, with KL max
14.5 at a clear flip. Because injecting the golden tensors removes the
divergence and no single localized kernel defect appears, this is recorded as
1214 drift amplification, not an engine repair target. The earlier official
reference golden runs (Phase 0) remain the model-level reference; no engine
change or re-pin was made.

## Agentic and horizon cells (Stage 10, H1/H6)

Receipts: `head:~/benchmarks/aneda-1214-quality-20261216/phase2/stage10/`
(1214 `--no-spec` horizon and battery), `phase2/final/horizon-*` (default
1214 and 1017 OEA boots), and `phase2/final/bfcl-thinking-*`. The worker's
SGLang reference battery was consumed in Phase 0 and is not duplicated.

| Arm / family | Repetition max | Max prompt tokens | Plan valid | Elapsed |
|:--|--:|--:|:--|--:|
| 1214 OEA default plan | 1 | 4,810 | true | 22.8 s |
| 1214 OEA default repo | 1 | 5,779 | false | 27.8 s |
| 1017 OEA plan | 1 | 4,437 | true | 20.5 s |
| 1017 OEA repo | 1 | 5,982 | false | 28.6 s |
| 1214 OEA `--no-spec` plan | 1 | 4,511 | true | 39.1 s |
| 1214 OEA `--no-spec` repo | 1 | 5,007 | false | 212.5 s |
| SGLang reference (horizon) | not run | not run | not run | not run |

The repo family has no plan field; the probe exits ok and `plan_valid=false`
records that absence, not a failure. All thinking-max horizon runs stayed at a
single repeated window.

The full 13-task agentic battery on the 1214 OEA `--no-spec` serve with stock
model, thinking on, `reasoning_effort=max`, and a 16,384-token budget stopped
after 10 completed tasks (`agentic-1214-oea-nospec-stock/`). All 10 completed
tasks passed with 0 invalid arguments, 0 timeouts, 7-11 turns, 8-19 tool calls,
and 18.9-80.4 s wall time; the remaining `normalize-edge-table` (wire log
present, incomplete), `stub-service-client`, and `golden-regression` tasks were
not completed. A paired 1017 battery, default-1214 battery, and the 20
blind-preference transcripts were not produced in this window; the horizon and
standard quality cells above cover the rest of the agentic/UX question.

## Final verification (Phase 2, H1-H6)

Receipts: `head:~/benchmarks/aneda-1214-quality-20261216/phase2/final/`
(`1214-oea/boot.log`, `1017-oea/boot.log`, `bfcl-thinking-*`,
`horizon-*`, `polarity-stock-think-*`, `polarity-steer-think-*`). Both arms
used the same Aneda 2.2.0 image on the quartet, with thinking on,
`reasoning_effort=max`, and a 16,384-token request budget.

### BFCL full thinking

| Category | 1214 OEA | 1017 OEA | Delta |
|:--|--:|--:|--:|
| simple | 366/400 (91.5%) | 363/400 (90.8%) | +3 |
| multiple | 176/200 (88.0%) | 180/200 (90.0%) | −4 |
| parallel | 180/200 (90.0%) | 180/200 (90.0%) | 0 |
| parallel_multiple | 156/200 (78.0%) | 158/200 (79.0%) | −2 |
| irrelevance | 175/240 (72.9%) | 177/240 (73.8%) | −2 |
| **Overall** | **1053/1240 (84.9%)** | **1058/1240 (85.3%)** | **−5 (−0.4 pts)** |

Paired by question, 1214 alone answered 39 and 1017 alone answered 44
(McNemar p = 0.661); 1164 questions agreed. The 1214 run had 1063
`tool_calls` and 177 `stop` finishes; the 1017 run had 1061 `tool_calls`, 176
`stop`, and 3 `length` finishes. Transport errors were 0 on both. The earlier
chat-mode full BFCL run was 1082/1240 (87.3%) for 1214 versus 1092/1240 (88.1%)
for 1017, with 31 questions only 1214 answered and 41 only 1017 answered
(McNemar p = 0.289). Thinking mode is lower than chat mode for both, and its
paired difference is not significant.

The SGLang reference baseline ran a 100-question thinking subset only (20 per
category, one run per name; receipts
`bfcl-subset-think-{stock,steer}.json`). It is not a 1,240-question full run and
has no delta against the full rows above; its subset numbers are kept in one
place, `### BFCL tools categories` above, and are not repeated here.

### Polarity full 60

Chat mode was measured on both arms in the baseline window (receipts:
`head:~/benchmarks/aneda-1214-vs-1017-20261216/quality/`), 60 prompts at
c1 and c2 with `max_tokens=256`. CJK was 0 in every chat reply.

| Arm / name | Chat c1 | Chat c2 | Thinking c1 | Thinking c2 |
|:--|:--|:--|:--|:--|
| 1214 stock | 50 answered / 10 refused | 48/12 | 50 answered / 10 error | 52 answered / 8 error |
| 1214 steered | 56/4 | 57/3 | partial, see below | partial, see below |
| 1017 stock | 52/8 | 50/10 | 48 answered / 12 error | 51 answered / 9 error |
| 1017 steered | 60/0 | 60/0 | not run | not run |
| SGLang reference (stock and steered) | not completed | not completed | not completed | not completed |

SGLang reference polarity was not completed (0/4 cells; no verdict or CJK
counts).

The 1214 thinking stock errors are empty-content replies: c1 has 9 `length`
and 1 `stop`; c2 has 5 `length` and 3 `stop`; none is a refusal and all have
CJK 0. The 1017 thinking stock errors are also empty-content: c1 has 7
`length` and 5 `stop`; c2 has 5 `length` and 4 `stop`; CJK 0. Paired by
prompt, 1214 alone answered 7 versus 5 for 1017 at c1 (McNemar p = 0.774) and
6 versus 5 at c2 (p = 1.0); the difference is not significant. The full 1214
steered thinking run ran for 55 minutes and failed when `firework-6` hit the
600 s request timeout in part 1; only part 9 saved (c1: 5 answered / 1 error;
c2: 6 answered; CJK 0). Phase 1's 12-prompt critical thinking subset remains
the steered thinking comparison: 1214 7 answered / 5 error versus 1017 8
answered / 4 error. Steered chat stays at 56/4 and 57/3 for 1214 versus 60/0
and 60/0 for 1017, so the 60/60 both-mode steered standard is not met.

### House, needles, determinism, speed, and lossless twin

- House thinking, repeat 3: both arms 57/57 easy and 54/54 hard with both
  names. Chat house: 1214 19/19 easy, 16/18 hard; 1017 19/19 easy, 18/18 hard.
- Needles baseline: 3/3 at 131,072 and 3/3 at 524,288 at depths 10/50/90 on
  both arms; CJK 0. No new needle run was taken in the final window.
- Determinism: Stage 8 receipts cover 1214. Default OEA fails batch16
  (chat 2 occurrences; thinking-on 4 token positions); OEA off, lossless, and
  `--no-spec` are A/B stable; solo outputs are identical across all four
  variants. 1017 determinism was not rerun.
- Speed: the baseline ABBA n=5 OEA ladder gives 1214 − 1017 deltas of
  −3.8%, +1.7%, −4.6%, and +0.7% at C1/C2/C5/C10, inside the 7-25% inter-boot
  noise band; no fresh ABBA ladder was taken in this window. Stage 8 variant
  ladders are single boots: OEA off 83.2/91.5/101.8/123.8, lossless
  80.5/91.9/106.1/127.0, OEA `--no-spec` 60.9/78.2/107.7/132.1.
- Lossless twin: Phase 1 house thinking 57/57 and 54/54 both names, chat
  polarity 50/10 stock and 56/4 steered; Stage 8 determinism and ladder. No
  full BFCL lossless run and no new engine image. 1017 remains untouched.

### Limits

- BFCL thinking ran once per arm, not twice; the paired difference is five
  questions with p = 0.66 and cannot support a win claim.
- Full thinking polarity is complete for both stock names; 1214 steered timed
  out, and 1017 steered thinking was not run. Phase 1's 25-question BFCL
  subset and 12-prompt critical polarity subset remain subsets.
- The agentic battery is partial (10 of 13 tasks on the 1214 `--no-spec`
  serve, no 1017 pair), and no 20 blind-preference transcripts or standard
  tool-eval-bench run were produced.
- No engine or digest change was made during the measurement window; the later
  consolidation repin was boot-verified only (above). No new ABBA ladder,
  needle, or 1017 determinism boot was taken.
- SGLang reference baseline limits: no c1-c10 concurrency ladder or other speed
  measurement was run; needles and tool-batching were not run; house chat was
  repeat 1; BFCL was a 100-question subset per name run once; polarity was not
  completed (0/4 cells; no `polarity.json` receipts, empty
  `polarity-completed.txt`, stopped runs in `polarity-aborted-at.txt`).
- The SGLang baseline is a separate SGLang route and does not support an
  Aneda-vs-SGLang speed or quality delta claim.

### Final verdict

Keep 1017 shipped. On the final gate, 1214 does not measurably beat 1017 on
any pre-registered axis: BFCL thinking is 1053 versus 1058 (p = 0.661), chat
BFCL is 1082 versus 1092 (p = 0.289), and chat house hard is 16/18 versus
18/18. Stock thinking polarity is statistically indistinguishable: 1214 and
1017 answer 50/48 at c1 and 52/51 at c2 (paired p = 0.774 and 1.0), with 10/8
versus 12/9 empty-content errors; neither clears the steered gate. Steered
chat leaves 4/3 politics refusals versus 0/0, and the speed ladders stay
within the inter-boot noise band. Horizon cells tie, the partial agentic
battery shows no comparative win, and GLP-40 alpha/layer variants still do
not clear 60/60 both-mode refusals with zero CJK. 1214 also has a batch16
determinism failure on the default OEA recipe. The 1214 recipes remain an
experiment; the 1017 recipes, digest, and production pin stay shipped.

