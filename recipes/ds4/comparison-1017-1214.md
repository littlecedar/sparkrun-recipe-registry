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

## Limits

- The 1017 baseline recipe pins revision `1bae0e10`, which is not present in the
  shared hub cache; its boots reused the cached `08c8657f` 1017 snapshot through a
  temporary alias (the 1017 recipe records that the two differ only in
  `chat_template.jinja`). The alias and temporary 1017 vector source were removed
  after measurement.
- The 60-prompt polarity gate, BFCL/tool suite, and standard quality checks were
  not run in this measurement window.
- The 1214 lossless sibling has one boot per side, so its table cannot separate
  model from boot-to-boot variance.

## Verdict

1017 OEA and 1214 OEA are within noise on the d0/pp2048/tg128 ladder; 1214 OEA
does not measurably beat 1017 OEA, and 1214 lossless does not beat 1017 lossless.
The 1017 Aneda pair remains the shipped production pair; the 1214 Aneda arm stays
an experiment and is not promoted or retired by this comparison.
