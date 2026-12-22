# `attic/ds4/` — archived DeepSeek V4 recipes

**What this is.** Arms retired from `recipes/ds4/`, kept **tracked** as provenance: a `bench_*` id
and a receipt path stay resolvable after the shipped row leaves. The lane guide and studies are in
[`README.md`](README.md), [`AGENTS.md`](AGENTS.md) and the `*.md` files beside them; this manifest
records the retirements.

## Pool-cap retirement (2026-12-15)

Frozen ranked list `retire-949b4908.json` (`tools/retire-select.py --json --now 2026-12-15T00:00:00Z
--base 949b4908`), retired under the 20 TB pool cap. Each line is the ranked-list row — rank · score
· newest evidence · verdict · model GB · family — and the model's disposition.

- `recipes/ds4/zz-deepseek-v4.1-flash-1017-fp4kv-tp4-1m-sglang.yaml` — #7 · 53.7 · 2026-12-01 · verdict failed · 0.0 GB in the listing (`hf cache ls` prints `1.0T`, which the tool's size parser cannot read; measured on disk: 510.3 GB, two revisions) · DeepSeek-V4.1-Flash. The FP4-KV TP=4 1M-context probe with the symbol-retarget and overlay launcher mods. Model `deepseek-ai/DeepSeek-V4.1-Flash-1017` **retained**: shared with eight shipped ds4 recipes (aneda, picom, knapcio, weightless) and cited across `tests/` and `tools/`.

## Ranked retirement for the flare arm (2026-12-17)

Ranked list `tools/retire-select.py --json --now 2026-12-17T04:33:37Z --base cc434650`
(base `cc43465015de8cc2d491c6e5c6af85b9e94c2317`), retired as the paired conservation
retirement for the flare weightless arm added in PR #606.

- `recipes/ds4/deepseek-v4.1-flash-1214-knapcio-tp4-1m-sglang-weightless.yaml` — #3 overall and #1 in `ds4` · 46.6 · 2026-12-16 · verdict none · 0.0 GB · DeepSeek-V4.1-Flash. The 1214 SGLang weightless arm (GLP-L40 per-request alpha, knapcio-sglang image). Model `deepseek-ai/DeepSeek-V4.1-Flash-1214` **retained**: cited by the flare weightless arm (`recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`) and `recipes/ds4/comparison-1017-1214.md`.

## Ranked retirement (2026-12-21)

Ranked list `tools/retire-select.py --json --now 2026-12-21T11:48:33Z --base 826434d2`
(base `826434d2135508c811adae3f3dbcf9bc865c366e`), retired as the paired conservation
retirement for the Nemotron 3.5 Decision arm added in PR #735; the #1 Qwen4 arm is
already claimed by open PR #704, so the #2 arm is archived here.

- `recipes/ds4/deepseek-v4.1-flash-1017-gsq-rco-coder-gguf-llamacpp.yaml` — #2 · 57.3 · 2026-12-16 · verdict failed · 0.0 GB · DeepSeek-V4.1-Flash. The 1017 GSQ-RCO Coder llama.cpp arm, archived at `attic/ds4/deepseek-v4.1-flash-1017-gsq-rco-coder-gguf-llamacpp.yaml`. Model `ISTA-DASLab/DeepSeek-V4.1-Flash-1017-GSQ-RCO-Coder-GGUF` **retained** in the archive for provenance.

## Ranked retirement for the debloat-safe Flare arm (2026-12-21)

Ranked list `tools/retire-select.py --json --now 2026-12-21T21:40:00Z --base 14fbe71b`
(base `14fbe71bcc892e696365b21d65fd2bf751e5130b`), retired as the paired conservation
retirement for the debloat-safe Flare weightless arm
(`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe.yaml`).
The #1 Qwen4 NVFP4 solo arm is already claimed by open PR #747 (its diff moves that arm
to attic), so the #2 arm is archived here; the active retirement batch
`retire-abac56e6a401` does not claim it.

- `recipes/ds4/zz-deepseek-v4.1-flash-1017-weightless-tp4-1m.yaml` — #2 overall and #1 in `ds4` · 52.9 · 2026-12-13 · verdict failed · 0.0 GB · DeepSeek-V4.1-Flash. The 1017 vLLM weightless TP=4 1M probe (local `spark-ds41f:1107` tag, never booted). Model `deepseek-ai/DeepSeek-V4.1-Flash-1017` **retained**: shared with shipped ds4 arms. Archived to `attic/ds4/zz-deepseek-v4.1-flash-1017-weightless-tp4-1m.yaml`.

## Ranked retirement (2026-12-22)

Retirement batch `retire-ab26df936e1d`, selected by the operator on the Lanes and Arms
page. Operator note: none.

- `recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml` — 32.4 · 2026-12-16T20:09:52Z · verdict none · 0.0 GB · DeepSeek-V4.1-Flash. Archived to `attic/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml` on 2026-12-22 under batch `retire-ab26df936e1d`. The lossy `PICOM_OEA=4,12,9` picom twin; model `deepseek-ai/DeepSeek-V4.1-Flash-1017` **retained**: shared with the shipped exact picom arm.

## Ranked retirement for the Loyal-6GB arm (2026-12-22)

Ranked list `tools/retire-select.py --json --now 2026-12-22T07:33:41Z --base 7d2af680`
(base `7d2af6801322`), retired as the paired conservation retirement for
`recipes/explore/loyal-6gb-ternary-llamacpp.yaml`. The #1 arm is claimed by the
active retirement batch `retire-abac56e6a401`, so this #2 overall arm is archived
here.

- `recipes/ds4/zz-ds4-1017-picom-interleave.yaml` — #2 overall and #1 in `ds4` · 52.4 · 2026-12-16T20:09:52Z · verdict failed · 0.0 GB · DeepSeek-V4.1-Flash. The unbooted PR #38 `--interleave-pct 50` experiment with a provisional image tag; model `deepseek-ai/DeepSeek-V4.1-Flash-1017` **retained**: shared with the shipped exact picom arm. Archived to `attic/ds4/zz-ds4-1017-picom-interleave.yaml`.

## Operator drain for the Picom memory-growth probe (2026-12-22)

- `recipes/ds4/zz-ds4-1017-picom-memory-growth.yaml` — the family #27 wrapper recipe that carries the pre-registered `MEMORY_GROWTH_MEASURE` harness. Measured 2026-12-07 on the four-rank picom serve: receipt `rcpt-3e3752581fbd`, run `run-745813c559d4`, `measured=1`, `validity.valid=true`, healthy boot, `oom_verdict=clean`; 983,040-token prompt (confirmed 982,947–982,975), ten unique-nonce repeats, 21 samples/rank. Peak growth **0.243 GiB** on node-31 (plateau 0.209 GiB), **0.000 GiB** on nodes 32–34; cap not reached (`admitted_bytes` 1,380,933,832 = 1.286 GiB of the 4.0 GiB cap). Verdict: `growth ≤ 0.243 GiB; cap not reached`. Retired 2026-12-22 after the measurement closed; model `deepseek-ai/DeepSeek-V4.1-Flash-1017` retained: shared with the shipped exact picom arm. Archived to `attic/ds4/zz-ds4-1017-picom-memory-growth.yaml`.
