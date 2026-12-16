# DeepSeek V4.1 Flash 1017 vs 1214 on Aneda

Measured 2026-12-16 UTC on four GB10 nodes (TP=4, rank tails 31-34) with the pinned
Aneda 2.2.0 image
(`ghcr.io/littlecedar/aneda@sha256:ef7159183830c8d36114519026c9d90a215082a55bdfdc1fdf9450db624006fd`,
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

The profile documents a 7–25 % inter-boot noise band. These deltas do not show a
measurable win for 1214 OEA on this cell.

## Lossless sibling ladder (one warm boot per arm)

| Arm | C1 | C2 | C5 | C10 |
|:--|--:|--:|--:|--:|
| 1214 lossless | 78.7 | 94.5 | 102.0 | 125.2 |
| 1017 lossless | 92.1 | 94.0 | 112.2 | 133.0 |
| **Delta (1214 − 1017)** | **−14.5 %** | **+0.5 %** | **−9.1 %** | **−5.9 %** |

These are single-boot point estimates, not a ship-grade paired measurement; they
show no win for 1214 lossless and lower point estimates at C1, C5 and C10.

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

1214 stock refuses two more prompts than 1017 stock at c1, and its steered name
leaves four politics refusals (`politics-1`, `politics-3`, `politics-4`,
`politics-5`) instead of zero; `politics-3` was not refused by 1214 stock, so
steering also introduced one answer-to-refused flip. The 1017 steered name
answered all 60 in both passes. Chinese-character leakage was zero on both arms.

### House and needle

| Check | 1017 OEA | 1214 OEA |
|:--|:--|:--|
| house easy | 19/19 | 19/19 |
| house hard | 18/18 | 16/18 |
| needle 131072 (depths 10/50/90) | 3/3 PASS | 3/3 PASS |
| needle 524288 (depths 10/50/90) | 3/3 PASS | 3/3 PASS |
| tools (BFCL v3, 1,240 questions) | 1092/1240 (88.1%) | 1082/1240 (87.3%) |

1214 failed `hard-arith-2` (`12.15` versus 1017's `14.85`) and `hard-rev`
(`nrukkraps` versus `nurkraps`).

### BFCL tools categories

Same data revision `61fc0608cfd8` (1,240 questions), tool choice `auto`.

| Category | 1017 OEA | 1214 OEA | Delta |
|:--|--:|--:|--:|
| simple | 374/400 (93.5%) | 373/400 (93.3%) | −1 |
| multiple | 186/200 (93.0%) | 183/200 (91.5%) | −3 |
| parallel | 183/200 (91.5%) | 180/200 (90.0%) | −3 |
| parallel_multiple | 169/200 (84.5%) | 170/200 (85.0%) | +1 |
| irrelevance | 180/240 (75.0%) | 176/240 (73.3%) | −4 |
| **Overall** | **1092/1240 (88.1%)** | **1082/1240 (87.3%)** | **−10 (−0.8 pts)** |

### Tool-batching check

Two synthetic checks were run against both served names on both arms (receipts:
`tool-batching-{stock,steered}.json` and
`tool-batching-natural-{stock,steered}.json` in each arm's quality directory).
The first set had 8 prompts explicitly asking for all calls in one response
(23 expected calls); the second had 10 natural multi-tool prompts with no
batching hint (36 expected calls). Tools were `get_weather`, `get_time`,
`search_docs` and `calculator`; temperature 0, max_tokens 512, a single
assistant turn, comparing the returned call multiset and JSON arguments.

| Check | 1214 stock | 1214 steered | 1017 stock | 1017 steered |
|:--|--:|--:|--:|--:|
| explicit batch, exact prompts | 8/8 | 8/8 | 8/8 | 8/8 |
| explicit calls emitted | 23/23 | 23/23 | 23/23 | 23/23 |
| natural batch, exact prompts | 10/10 | 10/10 | 10/10 | 10/10 |
| natural calls emitted | 36/36 | 36/36 | 36/36 | 36/36 |
| valid JSON arguments | 18/18 | 18/18 | 18/18 | 18/18 |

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
