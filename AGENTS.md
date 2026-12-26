# Repository Guidelines

Registry of **sparkrun** deployment recipes for Little Cedar Group's 6-node DGX Spark cluster
(GB10 Blackwell, 128 GB unified LPDDR5X, 200 GbE CX7 RoCE). The tree is git-distributed to the
cluster and to third parties, and is consumed by the `sparkrun` CLI as the `littlecedar` registry
(`Trusted=yes`, so recipe mods run unprompted at launch). There is no compiled application here:
the "source" is recipe YAML, bash mods, and stdlib-only Python tools and guards.

Counts in this document are never stated: a global count restated in prose changes with every test or
recipe added and turns unrelated PRs into conflicts on the same literal. The tracked recipe,
test-module and profile counts are derived by `python3 tools/doc-census.py` (its facts section), and
**the suite total is derived by discovery** — `uv run python -B -m unittest discover -s tests -v` runs
the suite, while `unittest.defaultTestLoader.discover("tests").countTestCases()` derives the total in
under a second without executing a test. `tests/test_doc_hygiene.py` fails when a count literal
reappears next to those nouns; `tools/doc-census.py --fix` upgrades legacy wording to the pointer form
and never inserts a number. What only a run can know stays a *dated snapshot*: **2026-12-09
— every tracked recipe passes plain `validate`, and `--strict` prints exactly the roster below over
the whole tracked tree (re-measured 2026-12-09, the date on this line: 148 tracked recipes scanned,
89 of them printing a finding, 26 with a warning and the rest suggestions only; an accuracy
declaration belongs inside `metadata:` where `unknown-top-level-key` does not fire; the roster names
every arm that prints any finding, warnings and suggestions alike, not only the warning arms it
listed before);
suite 1843 tests (derived by discovery, guard-checked) and 11 skipped on a clean checkout (8 in CI, 10 in this clone; §Testing & QA names every skip and its cause), the skip count dated 2026-12-01, from the run that produced it**. The snapshot is one
run over the tracked tree, so it is re-taken — never arithmetic-adjusted — whenever recipes are
added or retired, and every number in it carries the date of the run that produced it, never the date
it was edited. It deliberately carries no "n/m pass" fraction: `--fix` only normalises
wording, so a fraction would silently become a false statement the moment a recipe lands. The
working tree can carry in-flight drafts that git does not,
so `ls recipes/*/*.yaml` overcounts against the tracked tree the tool counts.

> **Fleet facts (operator-stated, 2026-12-03).** Six DGX Sparks, one GB10 each, 128 GB unified
> LPDDR5X per node, sm_121, 200 GbE CX7 RoCE. `.30` and `.35` are fenced for another project's
> autoresearch agent; `.31`–`.34` are ours. Fences live in **autofactoryd** (SQLite lease state,
> `fence_audit_log`); `tools/fleet-fence.py` writes them through its HTTP API. The workstation is
> the control side: the factory lives there, with its state in SQLite there. The head's `~/src`
> checkout is not kept in step with `origin/main`; how it updates is not described here.

## Contents

- [Priority](#priority)
- [Project Overview](#project-overview)
- [Architecture & Data Flow](#architecture--data-flow)
- [Key Directories](#key-directories)
- [Development Commands](#development-commands)
  - [Node hygiene — clean up after yourself (a rule)](#node-hygiene--clean-up-after-yourself-a-rule)
- [Code Conventions & Common Patterns](#code-conventions--common-patterns)
  - [Documentation zones (a rule)](#documentation-zones-a-rule)
  - [Recipes](#recipes)
  - [Published artifacts must be public (a rule)](#published-artifacts-must-be-public-a-rule)
  - [One package per image lineage (a rule)](#one-package-per-image-lineage-a-rule)
  - [Recipe comments](#recipe-comments)
  - [Mods](#mods)
  - [Evidence-grade lane prose (do not "tidy" these)](#evidence-grade-lane-prose-do-not-tidy-these)
  - [Git, secrets, and the second writer](#git-secrets-and-the-second-writer)
- [Important Files](#important-files)
- [Runtime/Tooling Preferences](#runtimetooling-preferences)
- [Testing & QA](#testing--qa)

## Priority

Clean, correct, bug-free code is the priority. Recipes, mods, tools and
autofactory's stage handlers exist to support durable, repeatable,
deterministic model and sparkrun recipe research; they are not the
research.

A measurement is only as good as the code path that produced it. A
defect that silently changes what boots, what is measured, or what is
recorded invalidates the research behind it, not just the run.

Fix a defect at the mechanism the moment it appears, and land the guard
or test that would have caught it before spending another boot on a
campaign. A workaround held in operator memory is not a fix.

Prefer the deterministic path: pinned digests, the resolved image id in
the receipt, explicit `env`, receipts that reproduce on the next boot.
The guards that hold these are [Testing & QA](#testing--qa).

**Every recipe benchmark reports cold and pre-heated working-condition passes (a rule).**
Run the ladder immediately after readiness (cold/first pass), then run a fixed explicit
preheat (recorded), then run the same ladder again on the same boot (warm/steady-state
pass). Warm is primary practical working-condition evidence; store cold and warm
separately with warmup order, cache/row-cache and telemetry context so a warmup effect is
never mistaken for a configuration or cache-size change. Autofactory's
`performance_assessment` enforces this for every lane and `benchmarks/receipts.py`
refuses cold-only, missing-warm or order-conflated receipts; manual `sparkrun benchmark`
holdouts follow the same rule (`benchmarking/README.md`).

## Project Overview

- **Recipes** (`recipes/`, one directory per lane; the tracked recipe count is derived by
  `tools/doc-census.py`) — v2 recipe definitions consumed by
  `sparkrun run @littlecedar/<filename-minus-.yaml>` on the cluster.
- **Mods** (`mods/`, 4 shared + `mod-template`; single-lane mods live in `recipes/<lane>/mods/`) —
  pre-launch container hooks that patch or stage files inside the serving image before the engine
  execs.
- **Benchmarking** (`benchmarking/`, the profile library — `llama-benchy` ladders,
  `standard-suite.yaml`, and the `pooling-ladder-{embed,rerank}.yaml` pair — plus an index README; the
  profile count is derived by `tools/doc-census.py`) — the curated
  profile library used by `sparkrun benchmark performance`.
- **Tuning** (`tuning/`) — only `README.md` is tracked; Triton MoE tuning configs are generated at
  runtime by `sparkrun tune` and no recipe references a vendored config.
- **Tests/tools** (`tests/`, `tools/`) — artifact guards and measurement CLIs; intentionally
  stdlib-only so they run on a head node, in a container, or on a laptop with no venv.

## Architecture & Data Flow

```mermaid
flowchart LR
  R["recipes/FAMILY/NAME.yaml"] -->|"sparkrun run @littlecedar/NAME"| S[sparkrun CLI]
  S -->|"mods: pre_exec, in order, as root"| M["mods/NAME/run.sh"]
  M -->|"writes, then reown() to cache owner"| C
  S -->|"command: rendered from defaults + placeholders"| C["serving container (sglang / vllm)"]
  C -->|"reads"| H["HF cache on the BeeGFS pool, bind-mounted at /cache"]
```

Load-bearing contracts:

- **`defaults:` reaches the engine only through a `{placeholder}`** in `command:` (or in another
  default's value, or an `env:` value), a runtime flag map / `BASE_CONSUMED_CONFIG_KEYS` entry, or an
  internal (`_`-prefixed) / `overrides[].when.config` key — `sparkrun/core/launcher.py:814-899`, with
  the consumed set assembled at `:870`. Anything else is a warning (`unmapped-config-key`) and a
  silent drop at the engine. Never delete a placeholder to silence a warning, and never add a default
  nothing consumes. An unknown **top-level** key is worse: it is swept into `runtime_config`
  (`sparkrun/core/recipe.py:1264-1270`), where only a by-name consumer reads it, and draws
  `misplaced-config-key` or `unknown-top-level-key` (`sparkrun/core/validation.py:1176-1272`). The full
  41-key rule set is in [`recipes/MECHANICS.md`](recipes/MECHANICS.md).
- **`command:` is YAML folded `>`** (every tracked recipe file). JSON-shaped defaults must keep their shell
  quotes inside the fold — `limit_mm_per_prompt: >-` with `'{"image": 4, "video": 1}'` — or
  word-splitting hands the engine four arguments.
- **`mods:` is an ordered dependency chain, not a set.** Recipe comments
  (`ORDER MATTERS`, `keep the config mod first`, `Must run LAST`) are load-bearing; reordering a
  labquant/EXL3 chain yields a tree that boots, answers, and is numerically wrong.
- **Mods run as root** in the container and must `reown()` anything created under `/cache/runtime` to
  the cache mount's UID/GID, or downstream user processes fail on root-owned leftovers. A non-zero
  mod exit tears the whole launch down, so transient failures log and continue.
- **The HF cache is one pool, not six copies** — each node reaches it at
  `${WOPR_USER_CACHE}/huggingface`, mounted at `/cache`; the bytes live on the BeeGFS pool at
  `/mnt/beegfs` (migration complete, owner-reported 2026-10-24: all models deduplicated, per-node
  duplicates deleted — `mad-science/BEEGFS-REPORT.md` round-5 addendum). There is no longer a per-node
  body for a model to be fanned out to; **boots read weights over the fabric, which is why boot times
  may be longer than the node-local era**. The mount is
  `_netdev,nofail` and **boot-time persistence is still unverified**: after a slow pool mount a
  container can see an empty `/cache` instead of an error, so assert the model path exists before
  blaming a recipe for an empty reply.
  The **`WOPR` cluster profile is configured for this**: `distribution.model` = `enabled: false`,
  `skip_fan_out: true`, `preserve_perms: false` on the head's
  `~/.config/sparkrun/clusters/WOPR.yaml` (applied 2026-10-24; backup
  `WOPR.yaml.bak-pre-shared-cache-20261024` beside it), so sparkrun neither downloads nor rsyncs
  models at launch — a model missing from the pool fails at engine load, loudly. **Caveat, dry-run
  verified**: a launch that passes bare `-H <node>` builds an anonymous cluster carrying the safe
  defaults and **will still fan out models** — name the cluster (`--cluster WOPR`) or launch against
  the cluster's own host set. **Tuning is deliberately NOT disabled**: a Triton tuning cache would
  inherit `distribution.model`'s prefs, but `~/.cache/sparkrun/tuning` is node-local ext4 with
  per-node divergent contents (`.30` sglang+vllm, `.34` sglang only — probed 2026-10-24), so the
  profile spells out `distribution.tuning` = `enabled: true`, `skip_fan_out: false`,
  `preserve_perms: true` (the defaults) to keep the real fan-out; a pool-backed tuning cache would be
  the follow-up if node-local divergence ever bites.

## Key Directories

| Path | Contents |
|---|---|
| `recipes/3d/` (1), `recipes/cybersec/` (7), `recipes/decision/` (5), `recipes/ds4/` (9), `recipes/explore/` (24), `recipes/glm/` (0), `recipes/hy/` (3), `recipes/ifm/` (3), `recipes/inkling/` (2), `recipes/liquidai/` (8), `recipes/ling/` (2), `recipes/media/` (14), `recipes/mistral/` (2), `recipes/muse/` (2), `recipes/ornith/` (4), `recipes/qwen3/` (0), `recipes/qwen4/` (5), `recipes/rag/` (7) | Recipes by model family, each lane keeping one `README.md`, with lane state and constraints in `attic/<lane>/AGENTS.md` (counts re-measured 2026-11-22; inkling and explore recounted 2026-12-02; inkling pruned 2026-12-16; qwen4 recounted 2026-12-09; ling split out 2026-12-15 and trimmed 2026-12-16; rag recounted 2026-12-15; liquidai d1/smoke moved in 2026-12-16; hy split out 2026-12-16; decision pruned 2026-12-16; mistral and muse split out 2026-12-22; batch retire-abac56e6a401 pruned 13 arms across cybersec, decision, ds4, glm, inkling, ornith and qwen3 on 2026-12-21). The Decision lane (four arms: JEV-27B, clef-flash, the Sol-2B Q8_0 GGUF llama.cpp arm and the Timestral forecaster; JEV-9B, Kai, Sol vllm-srun, Nox, d3-edge, kev and laya retired to `attic/decision/` on 2026-12-16), the Explore lane (twenty-four arms — the 2026-10-19 keeper sweep, the 2026-10-22 Spark-X2.6 pair and probes, the Ripple-65B Preview cells and the 2026-11-20 authored probes; the Inkling 2 Small probe moved to `recipes/inkling/` on 2026-12-02; the Ling arms moved to `recipes/ling/` on 2026-12-15; the LFM3 fleet-smoke vehicle moved to `recipes/liquidai/` on 2026-12-16; the Hy arms moved to `recipes/hy/` on 2026-12-16; the measured-rejected probes — the INT8 tier, the NGRAM route and the Mellum `mmap` A side — retired to `attic/explore/` on 2026-11-20, the three Kimi-K3.1-Pro pruned-75 arms on 2026-11-21 once the engine refused their KV cache at any rank count, and the Kolibri-1 APEX GGUF and MiMo-V2.6-Flash trial on 2026-12-22 as ranked conservation retirements for the two Mistral NemoChonk arms), the Ling lane (the one-node Ling-3.0-flash-int4 arm plus the LingSante-3.1-flash-MXFP4 arm), the Hy lane (the shipped Hy-MT3-30B-A3B Q4_K_M arm, its BF16 vLLM route, the two Hy4-flash probes), the Media lane (fourteen recipes split out of Explore/Decision 2026-10-22: drama-3 TTS, Kokoro TTS, Qwen-Image 2.1 Diffusers script plus its 4-step variant, the same Qwen-Image checkpoint served natively by vLLM-OMNI as an authored-not-booted arm, the LTX-2.5 22B T2V ComfyUI script and runbook, the humanizer Q6_K rewriter, plus `zz-` probes for MiniMax-H3 and pyannote diarization, and the Kromoss MossImage 5B script) and the Cybersec lane (eleven arms: seven SGLang — the six shipped ones plus the ablated Ornith 122B moved in from the ornith lane 2026-11-04 — two vLLM-route companions and the boot-verified OrcaCyber llama.cpp pair) and the GLM lane (no shipped arms: its two TP=4 EXL3 TensorFold arms and the Flash second-boot twin retired to `attic/glm/` on 2026-12-21 in batch `retire-abac56e6a401`) and the ds4 lane (the shipped knapcio TP=4 SGLang arm re-pinned 2026-10-26 to the upstream-adapter trial build, its TensorFold TP=2 companion, the GGUF llama.cpp arm, and the picom (`dsgb10`) exact/lossy pair shipped 2026-11-18 — an external from-scratch TP=4 engine behind the vllm-distributed family contract; the EXL3 probe arm, the stock main-tree S0 control, and the 14 TP≥4 `zz-` survey and probe arms are archived in `attic/ds4/`, the b12x parity arm since 2026-10-26 and the rest on 2026-11-18) and the Mistral and Muse lanes (each one shipped TP=1 Flare GLP weightless arm) carry `README.md` lane docs. The Qwen3-VL embedding/reranking pairs moved out of `recipes/qwen3/` into `recipes/embed/` and `recipes/rerank/` on 2026-10-10 and merged into `recipes/rag/` on 2026-12-15 (`tests/test_qwen3_vl_embeddings.py` still guards all four); the qwen3 no-spec control recipe was retired to `attic/qwen3/` with its metrics moved into `attic/qwen3/AGENTS.md`. Two lanes carry a `README.md` beyond a single shipped arm — `recipes/3d/` (`3d-qwen35-4b-3d-coder-arm`, `3d-model-survey`) and `recipes/liquidai/` (eight arms — the LFM3 family, the two d1 system-one scorers and the fleet-smoke vehicle — plus `liquidai-finetune-toolkits`, whose survey lands in `recipes/liquidai/finetuning/`) |
| `recipes/glm/` | No shipped recipes: both TP=4 EXL3 TensorFold arms (`glm-5.3-flash-exl3-tp4-1m-tensorfold-sglang.yaml`, `glm-5.3-exl3-3bpw-tp4-1m-tensorfold-sglang.yaml`) and the Flash second-boot twin were retired to `attic/glm/` on 2026-12-21 in batch `retire-abac56e6a401`. The lane-local launcher mods remain under `recipes/glm/mods/`; receipts, revision pins and the research archive live in `README.md` and `attic/glm/` |
| `attic/` | Tracked recipe/doc archive: 5 retired EXL3 vLLM recipes (+ tuning configs), their EXL3 patch/cache mods, the 2026-10-26-retired vLLM b12x parity arm `zz-ds4-1017-b12x-vllm-parity.yaml`, and the 14 TP≥4 `zz-` experiment arms retired 2026-11-18 (SM121 survey + picom probes; every one booted or refused on record, per the lane's attic index) in `attic/ds4/`, 30 arms, the closed input-scale mod, 9 archived benchmark profiles, + `ARMS-MANIFEST.md` in `attic/qwen4/`, the withdrawn K2-Horizon MoVA sub-lane (4 arms + its gate mod + guard + the RoCE env mod) in `attic/ifm/` plus three retired IFM 7B arms (plain and NGRAM `k2-horizon-7b-fp8-*`, and the UNO tree probe `zz-k2-horizon-7b-uno-tree-sglang.yaml`) in `attic/ifm/arms/` — recipes (the count is derived by `tools/doc-census.py`) files in that directory, counted 2026-10-21, the retired qwen3 no-spec control recipe, its spec-metrics guard mod, and 3 archived benchmark profiles in `attic/qwen3/` (metrics in `attic/qwen3/AGENTS.md` §6), `attic/ornith/` (4 archived arms, plus the 3 measured-rejected 122B survey arms retired 2026-11-22 — the two no-drafter probes and the DFlash2 arm, all token salad / zero acceptance), `attic/explore/` (25 archived Explore arms + `ARMS-MANIFEST.md`), `attic/glm/` (4 archived arms + `ARMS-MANIFEST.md`). Not served by the registry, but referenced by tests, benchmarks, and tools. `attic/<lane>/RECEIPTS.md` is the frozen receipt digest: `autofactory gc-sweep` appends one line per retired receipt before deleting that receipt's row and artifact tree, and never rewrites a line |
| `mad-science/` | Research notes — claim traces and experiments, not recipes and not shipped. Index in `mad-science/README.md`; unresolved owner questions are `awaiting_approval` items in autofactory, settled ones in `mad-science/TODO.md` §"Settled questions" (`mad-science/QUESTIONS.md` keeps the `#N` numbering and the migrated-ask mapping). `queue.json`, `queue.schema.json`, `QUEUE.md`, `REGISTER-DESIGN.md`, `STATUS.md` and `import-legacy-20261206.json` are frozen provenance since 2026-12-06, archived in `autofactory-temporal/docs/legacy/mad-science-queue/` (2026-12-25; the live factory is autofactory-temporal). Not served by the registry |
| `mods/` | Shared mods only (used by ≥2 lanes): 4 + `mod-template/`, the authoritative harness. A mod relevant to a single lane lives at `recipes/<lane>/mods/<mod>/` |
| `flare-glp/` | The single shared serving-runtime build for all six `runtime: flare-glp` arms: `Dockerfile` (stock Hyperflare `flare` + `flare-glp-proxy`, proxy tests, CLI flag gates, link/RDMA checks), `pin.json` (canonical image digest, build tag, upstream `flare_ref`, proxy source revision), `build.sh`, and the Rust `flare-glp-proxy/` crate. `tools/repin-flare-glp.py` updates or checks the pin across all six recipes, census, and active docs. |
| `tests/` | The test modules (`tests/test_*.py`; the count is derived by `tools/doc-census.py`), plus one tracked `*.sync-conflict-*.py` fixture that the conflict-copy guard expects |
| `tools/` | stdlib scripts (CLIs, fixture generators and guards; `tools/README.md` is the index): bfcl-eval, pooling-bench, needle-haystack, quality-battery, jev-decision-bench, decision-tandem, decision-ensemble, decision-ladder, cache-audit, build-dsv41-*, gate-37111, qwen4-quality-eval, safe_text, synthetic_png, eval-suite, agentic-horizon-probe, horizon-analyze, refresh-sweep, boot-watchdog, diarize-fixture, diarize-score, enable-io-uring, forecast-bench, forecast-fixtures, humanizer-analyze, humanizer-measure, doc-census, check-pr-body, longctx-cell, h2h-client |
| `plugins/` | Two modules installed as one small distribution (`pyproject.toml`, two `sparkrun.plugins` entry points, editable into the sparkrun tool): `pooling_bench_framework.py`, the out-of-tree `BenchmarkingPlugin` driving `tools/pooling-bench.py` for a `framework: pooling-bench` profile, and `aneda_runtime.py`, the Aneda lane's `RuntimePlugin` that renders the launcher argv in `recipes/ds4/mods/aneda-launcher/`. Not registry assets, not stdlib-only: both import `sparkrun` and load only *inside* a sparkrun process (`tools/README.md` §plugins/ explains the install and the ranges stock 0.4.3 reads). The repo root's `plugin.toml` makes the same pair a managed source copy (`sparkrun plugins add <repo>`, module `sparkrun_recipe_registry_plugins`), and `[tool.uv] exclude-dependencies` keeps `uv sync` at jinja2. |
| `autofactory/` | The factory that replaced the campaign director: `autofactory/` (`api.py`, `db.py`, `scheduler.py`, `leases.py`, `executor.py`, `pipeline/`, `webdjango/`), `bin/autofactory` (CLI over the HTTP API), its acceptance tests, `docs/` and `systemd/`. A **second uv project** with its own `pyproject.toml`/`uv.lock` (stdlib only; the `web` extra adds Django); `tools/run-arm.sh` stays the per-arm executor. Live-zone obligations apply — `autofactory/AGENTS.md` and `autofactory/docs/` carry the detail, and the gate runs its suite with `uv run --project autofactory --frozen --extra web python -B -m unittest discover -s autofactory/tests -t autofactory` |
| `benchmarking/` | The benchmark-profile library (derived by `tools/doc-census.py`): `llama-benchy` ladders + `standard-suite.yaml` + the `tool-eval-bench` profile + the `pooling-bench` ladder, + README index (flat, recipe-agnostic); the families stranded by the lane cuts live in `attic/qwen4/profiles/` and `attic/qwen3/profiles/` |
| `.sparkrun/registry.yaml` | Registry manifest: `recipes: recipes`, `tuning: tuning`, `benchmarks: benchmarking`, `mods: mods` |
| `.local/` | Git-ignored: `CONFIDENTIAL.md` (defines `${WOPR_*}` cluster vars), `sparkrun-home/` (HOME override) |
| `.omp/skills/` | **Local-only omp operator skills for autofactory recipe work** — `.omp/` is git-ignored, so a fresh clone has none; the skills (`sparkrun-recipe-edit-to-boot`, `sparkrun-recipe-boot-triage`, `sparkrun-recipe-test-boot`, `sparkrun-recipe-launch-debugging`, `sparkrun-recipe-comment-hygiene`, `sparkrun-recipe-index-audit`, `sparkrun-index-table-row-edit`, `sparkrun-recipe-revision-drift-survey`, `sparkrun-benchmark-campaign`, `sparkrun-lane-quality-measurement`, `sparkrun-lane-doc-consolidation`, `sparkrun-mod-placement`, `sparkrun-tracked-file-ip-hygiene`, `retire-sparkrun-recipe-to-attic`, `audit-orphan-artifacts-sparkrun` — one `SKILL.md` per skill, discovered natively at *project* scope when present and this repo is the working directory (no symlinks or config needed); autofactory stage workers run with skills disabled. Cluster-ops, monitoring, gateway, evidence-store and session-workflow skills deliberately stay user-global in `~/.omp/agent/managed-skills/`. Discovery is startup-time, so an edit applies at the next session start. `learn`/`manage_skill` still write to the global root — a new recipe skill must be moved here by hand; nothing under `.omp/` is tracked. |

## Development Commands

```bash
uv sync                        # jinja2 only (a wheel); no C toolchain needed
mkdir -p .local/sparkrun-home  # fresh clone; git-ignored
sparkrun --version             # requires >= 0.3.8 (0.4.0 verified locally)
```

**Every `sparkrun` call needs the HOME override**, otherwise it dies on
`PermissionError: ~/.config/sparkrun/registries.yaml` before reading any recipe:

```bash
H=$PWD/.local/sparkrun-home
HOME="$H" sparkrun recipe validate recipes/qwen4/qwen3.8-flash-next-nvfp4-labquant-sglang.yaml
```

**But that override is not for a quartet boot of the ds4 arm.** Measured 2026-10-23: with
`HOME=$PWD/.local/sparkrun-home`, the four-rank ds4 serve mounts an **empty HF cache** (model-cache
publication lease error — no 475 GB body) and a **root-owned runtime tree**, so chat-template staging
fails with `PermissionError` on ranks 2/3. Every successful boot that day used the real `HOME`; keep the
override for `recipe validate` and single-node work.

**A bump boot must pass the recipe file path, never a registry-qualified ref.**
`@littlecedar/<name>` resolves the *published* registry clone, not the worktree, so a recipe
whose `container:` line was just edited still launches the previous image. Measured
2026-10-22: with the worktree at `v0.5.22@sha256:e3a4f060…`,
`sparkrun run @littlecedar/ornith-1.5-35b-a3b-nvfp4-dflash2-sglang` booted
`v0.5.21@sha256:b1259f3e…` (its launch log's `Image:` and `Distributing image` lines name the old
digest, and the engine reported `sglang: 0.5.21`) while the same command with
`recipes/ornith/ornith-1.5-35b-a3b-nvfp4-dflash2-sglang.yaml` booted the new one.
Use a registry ref only when the published copy is what you mean to serve.

**And refresh the registry clone before booting a changed shared mod.** A `@littlecedar/mods/<name>`
**Superseded on the head (2026-12-03): the head runs no git — see the fleet-facts block at the
top. This clone refresh applies to the serving nodes' own checkouts.**
ref is served from that registry's per-host clone — named registries live at
`~/.cache/sparkrun/registries/<name>` (`sparkrun/core/registry.py:1196`; URL-added ones under
`_url_<hash>`) — and the registry manifest pins **no commit**, so the clone is whatever that host last
fetched. Refresh it before the boot:
`git -C ~/.cache/sparkrun/registries/littlecedar fetch --prune origin && git -C … pull --ff-only`.
When `pull` refuses with `unable to update local ref` or `Cannot fast-forward to multiple branches`
(two tracking refs for one remote), take the branch explicitly:
`git fetch origin main && git merge --ff-only FETCH_HEAD`. Measured 2026-11-07: a stale clone's
launcher silently ignored `--serve-debug acceptance` and the campaign still reported **rc=0 measured**;
refreshing the clone on all three hosts (the head and both serving nodes) is what engaged the instrument. This
applies to any shared-mod edit a boot must pick up, not only to a pin bump.

**The scheduled `registry_sync` task keeps those clones current, and a fence start proves the
recipe.** Seeded every ten minutes (`[registry_sync] registries = ["littlecedar"]`, `branch`,
`interval_s`), it fast-forwards each configured clone on the head and — when one already exists — on
the daemon host through a private ref, deepening a shallow clone in bounded rounds before it calls a
refusal; a dirty, detached or locally-diverged clone is refused with its sha and nothing is written.
One `registry_sync.synced` fact per pass is the history, and `watch` reports a clone that cannot
serve as `registry_freshness`. A `kind = "sparkrun"` fence start is gated on content, never a
timestamp: the head, as the start's own ssh user and environment, must list exactly one entry for
the fence's `@littlecedar/…` ref inside `~/.cache/sparkrun/registries/<name>`, and that file's
sha256 must equal the fence's recorded `recipe_revision` (`registry-clone-unreadable` /
`recipe-absent` / `recipe-ambiguous` / `recipe-revision-missing` / `recipe-revision-mismatch`).
A commit to a pinned recipe therefore blocks that fence's next start until the fence is re-pinned
with the new sha; the watch `warn` names it, and the re-pin is one fence edit.

**And extend that to the pin itself: commit before you boot, re-tag after a pull.** Two ways a bump
campaign silently measures the previous engine, both hit on 2026-10-22. (1) `docker pull
repo:tag@sha256:…` stores the image **untagged** — a peer's `docker image prune` on the shared fleet
then deletes the very build you pulled, so re-tag it at once (`docker tag lmsysorg/sglang@sha256:e3a4f060…
lmsysorg/sglang:v0.5.22`). (2) This working tree is shared with concurrent sessions: another
session's `git pull`/`checkout` in this worktree reverts your **uncommitted** `container:` edit in
place, and the next boot launches the previous image. Commit the pin before the first boot, and
assert it before every boot with `grep -q <new digest> "$f" || exit 3`.

The repo-mandated gate after every edit:

```bash
set -e
H=$PWD/.local/sparkrun-home
uv run python -B -m unittest discover -s tests
uv run --project autofactory --frozen --extra web python -B -m unittest discover -s autofactory/tests -t autofactory
for f in recipes/*/*.yaml; do HOME="$H" sparkrun recipe validate "$f" >/dev/null; done
for s in mods/*/*.sh recipes/*/mods/*/*.sh; do bash -n "$s"; done
for p in mods/*/*.py recipes/*/mods/*/*.py tools/*.py plugins/*.py; do uv run python -m py_compile "$p"; done
find mods recipes tools tests plugins autofactory -name __pycache__ -type d -exec rm -rf {} +
```

- **Never push red: `tools/push-gate.py` is the first CI checks run against the commit you are pushing.**
  Measured 2026-11-08: `gate` runs #1205–#1210 were six consecutive red pushes — five a stale stated suite
  total, one an RFC1918 literal in tracked prose — six emails for failures those commits already carried.
  Run `uv run python -B tools/push-gate.py` before any push: it extracts `git archive HEAD` (the committed
  tree, not this shared clone's worktree, which carries a peer's uncommitted count edit), then runs
  `.githooks/commit-msg` over every commit being pushed, `test_doc_hygiene` (no stated count in
  the entry points), `test_tracked_address_hygiene`,
  `bash -n` over shell files changed against `origin/main` — about three seconds, and it quotes
  the exact assertion CI prints, plus
  `tools/doc-census.py --fix` when legacy numeric wording is the cause. A non-zero exit is a refusal to
  push, not a warning. It re-executes itself under `.venv/bin/python`, because a bare `python3` cannot import
  every test module (no `jinja2`) and would file a false red against a correct number.
  `git config core.hooksPath .githooks` also installs `pre-commit`, `commit-msg` and `pre-push` in a
  human's clone; the hooks are a convenience, never the mechanism, since parallel sessions do not
  install hooks — the push gate runs `commit-msg` itself and CI runs the PR-body check.
  `pre-commit` refuses a commit made in this shared clone outright: a linked worktree
  (`python3 tools/agent-worktree.py new <slug>`) is where work belongs, and
  `ALLOW_SHARED_CLONE_COMMIT=1` is the operator's deliberate override.
- **A green claim must name its command and its machine.** On 2026-10-30 five consecutive commits were
  reported green off a local suite while CI failed every one: the new test ran a tool with no `--manifest`,
  so it read an untracked `.scratch/` file that exists on the workstation and nowhere else. The failure was
  environment-dependent, which means the report could not be falsified by the reporter — only by a reader who
  ran `gh`. State the command, state where it ran, and for anything pushed, read the run:
  `HOME=/home/siv gh run list --repo littlecedar/sparkrun-recipe-registry --limit 1 --json headSha,conclusion`.

- **A causal claim must name its discriminator, not only its command.** The sibling of the rule above:
  a sentence that attributes a cause — "the tool is broken", "the engine got slower", "the node is
  degraded" — is not finished until the one command that would print something *different* if that cause
  were absent has run, and its real output is quoted. Register the falsifier *before* the explanation
  forms; when the story makes the instrument wrong rather than the world surprising, run the instrument's
  own self-check first — all four self-inflicted diagnoses of 2026-10-30 had that shape, each fell to a
  single `command -v`/`ls`/grep, and two wrong claims shipped. The durable form of the fix is a gate,
  never a note: `tools/run-arm.sh:271-276` (`rc=7`, `REPLAYED, NOT MEASURED`) is the model, because the
  replay that cost two boots can no longer be reported as a measurement. Procedure: skill
  `falsify-before-claiming`.

- **Plain `validate` is the gate, not `--strict`**: every tracked recipe passes plain `validate`, and
  `--strict` prints exactly the findings in the roster below — it adds none of its own and only exits
  non-zero on the rows whose findings include a `warning`. Re-measured 2026-12-09 over every tracked
  recipe, so the snapshot was re-taken rather than
  adjusted: rows carry `unpinned-model-revision` — the pin never reaches the engine as
  `--revision` — one carries `deprecated-topology` instead, and every other row carries suggestions
  only, which never gate. No denominator is written here for the reason the snapshot
  paragraph gives: a fraction that scales with the tree goes stale silently. Findings are listed in
  the order `validate` prints them, `n×` where the same suggestion fires more than once:

  | Recipe | Findings |
  |---|---|
  | `cybersec/orcacyber-nano-1.0-15.7g-dflash2-llamacpp.yaml` | `restated-managed-path` |
  | `cybersec/zz-devsecllm-ornith-1.5-122b-nvfp4-ablated-dflash2-sglang.yaml` | `restated-managed-path` |
  | `decision/timestral-209m-forecast-cpu.yaml` | `inline-script`, `restated-managed-path` |
  | `ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml` | `unknown-top-level-key` |
  | `ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml` | `unknown-top-level-key` |
  | `ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml` | `unpinned-model-revision` |
  | `ds4/deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml` | `unpinned-model-revision`, `recipe-metadata` |
  | `ds4/zz-deepseek-v4.1-flash-1017-fp4kv-tp4-1m-sglang.yaml` | `unpinned-model-revision` |
  | `rag/mistral-multimodal-embed-1b-transformers.yaml` | `restated-managed-path` |
  | `rag/qwen3-vl-embedding-2b-vllm-b12x.yaml` | `unpinned-model-revision` |
  | `rag/qwen3-vl-embedding-8b-awq-4bit-vllm-b12x.yaml` | `unpinned-model-revision` |
  | `rag/skill-venus-embedding-0.6b-vllm.yaml` | `recipe-metadata` |
  | `explore/flint-40b-a2.5b-ud-q3k-xl-llamacpp.yaml` | `recipe-metadata` |
  | `explore/kolibri-1.1-fp8-vllm.yaml` | `recipe-metadata` |
  | `ling/lingsante-3.1-flash-mxfp4-tp4-sglang-nograph.yaml` | `recipe-metadata` |
  | `explore/poolside-laguna-xs-2.1-nvfp4-dflash-vllm.yaml` | `restated-managed-path` |
  | `explore/ternary-bonsai-2-9b-q2_0-llamacpp.yaml` | `recipe-metadata`, `restated-managed-path` |
  | `explore/zz-haru-4b-bf16-duplex-s2s-vllm-omni.yaml` | `unpinned-model-revision` |
  | `hy/hy4-flash-220b-nvfp4-tp2-vllm.yaml` | `restated-platform-env` |
  | `explore/zz-kimi-k3.1-pro-superexpert-24b-q4p-ref-vllm.yaml` | `unpinned-model-revision` |
  | `explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp.yaml` | `restated-managed-path` |
  | `hy/hy-mt3-30b-a3b-q4km-llamacpp.yaml` | 2× `recipe-metadata` |
  | `ifm/k2-horizon-0.9b-bf16-uno-sglang.yaml` | `restated-managed-path` |
  | `ifm/k2-horizon-7b-fp8-uno-sglang.yaml` | `restated-managed-path` |
  | `inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` | 2× `recipe-metadata`, `restated-managed-path` |
  | `inkling/inkling-2-mini-pi-adapted-lora.yaml` | `recipe-metadata` |
  | `liquidai/zz-liquidai-d1-omni-2b-q8-systemone-llamacpp.yaml` | `recipe-metadata` |
  | `liquidai/zz-liquidai-lfm3-audio-2b-llamacpp.yaml` | `recipe-metadata` |
  | `liquidai/liquidai-lfm3-omni-2b-llamacpp.yaml` | `recipe-metadata` |
  | `liquidai/zz-liquidai-lfm3-vl-2b-llamacpp.yaml` | `recipe-metadata` |
  | `media/audio8-realistic-air-0.6b-bf16-transformers-tts.yaml` | `restated-managed-path` |
  | `media/idol-1.8b-bf16-3dgs-script.yaml` | `restated-managed-path` |
  | `media/inworld-voice-isolator-gpu-script.yaml` | `restated-managed-path` |
  | `media/kokoro-82m-tts-cpu.yaml` | `unpinned-model-revision` |
  | `media/kromoss-mossimage-5b-bf16-diffusers-script.yaml` | `unpinned-model-revision`, `restated-managed-path` |
  | `media/ltx-2.5-22b-nvfp4-t2v-comfyui-script.yaml` | `restated-managed-path` |
  | `media/moss-image-sft-5b-bf16-diffusers-script.yaml` | `unpinned-model-revision`, `restated-managed-path` |
  | `media/phonon-31m-tts-cpu.yaml` | `recipe-metadata`, `restated-managed-path` |
  | `media/qwen-image-2.1-turbo-7b-bf16-diffusers-script.yaml` | `restated-managed-path` |
  | `media/viggle-remake-h3-lora-v2v-comfyui-script.yaml` | `restated-managed-path` |
  | `ornith/ornith-1.5-35b-a3b-nvfp4-dflash2-sglang.yaml` | 2× `restated-managed-path` |
  | `ornith/ornith-1.5-35b-a3b-nvfp4-yarn-1m-sglang.yaml` | `restated-managed-path` |
  | `ornith/zz-cyankiwi-ornith-1.5-122b-awq-int4-dflash2-sglang.yaml` | `restated-managed-path` |
  | `qwen3/qwen3.8-27b-mlx4bit-tensorfold-sglang.yaml` | `unpinned-model-revision` |
  | `qwen3/qwen3.8-27b-nvfp4-dflash2-sglang.yaml` | `deprecated-topology`, `restated-managed-path` |
  | `qwen3/zz-qwen3.8-27b-pi-adapted-lora-sglang.yaml` | 2× `restated-managed-path` |
  | `qwen4/qwen3.8-flash-next-nvfp4-labquant-highcon-sglang.yaml` | `restated-managed-path` |
  | `qwen4/qwen3.8-flash-next-nvfp4-labquant-sglang.yaml` | `restated-managed-path` |
  | `qwen4/qwen3.8-flash-next-nvfp4-solo-vllm-b12x.yaml` | `restated-managed-path` |
  | `qwen4/qwen4-35b-a3b-q4km-mtp-llamacpp.yaml` | `restated-managed-path` |
  | `qwen4/zz-labq-no-diag.yaml` | `restated-managed-path` |
  | `qwen4/zz-qwen3.8-flash-next-ud-q3k-xl-llamacpp.yaml` | `recipe-metadata` |
  | `qwen4/zz-qwen38-next-vllm-tp2-pinned.yaml` | `unpinned-model-revision`, 2× `restated-platform-env` |
  | `rag/qwen3-vl-reranker-2b-vllm-b12x.yaml` | `unpinned-model-revision`, `restated-managed-path` |
  | `rag/qwen3-vl-reranker-8b-vllm-b12x.yaml` | `unpinned-model-revision`, `restated-managed-path` |

  The arms the roster above flags `unpinned-model-revision` either pass the prepared path through
  `{model}` or serve a model set baked into the image (`kokoro`), so the missing `--revision` does
  not select a different artifact; `unpinned-model-revision` is the known false positive the lanes
  document, not a boot risk (`sparkrun/core/validation.py:837-914`). Never edit a recipe merely to
  clear a `suggestion` (such as deliberate `/cache/runtime` paths flagged `restated-managed-path`)
  or a documented, deliberate warning.
  The four RAG pins added 2026-10-22 are the same class: `{model}` renders to the prepared
  snapshot there too, so the pin selects the bytes and the engine never resolves a ref.
- `py_compile` leaves `__pycache__/`; the suite's own child processes may recreate it even under
  `-B`, so keep the cleanup line.

Render before launching; `-n` alone errors with `No hosts specified`:

```bash
HOME="$H" sparkrun run <recipe> -H <node> -n            # print the rendered command
HOME="$H" sparkrun run <recipe> -H <node> -n | grep -- '--your-flag'
```

`-o key=value` overrides recipe defaults and `-b key=value` passes benchmark args (both repeatable);
`-v`/`-vv`/`-vvv`, `-q` for scripting. Lifecycle: `sparkrun status` → task IDs, `sparkrun logs <id>`,
`sparkrun stop <id>` (**bulk teardown is `sparkrun stop --all --cluster <name>` or `--all --hosts <list>`;
bare `sparkrun stop all` parses `all` as a recipe TARGET and exits `Recipe 'all' not found`**).

**An image override is `--image`, never `-o container=`.** The `vllm-distributed` runtime does not read
the `container` key off the `-o` override layer (measured 2026-11-07: the media lane's repin launches ran
the recipe's own pinned image while `-o container=<ref>` sat unread), so a session that "checks" a new
digest that way measures the old one. Use `--image <ref>`; treat `-o container=` as unverified for any
runtime whose image is not the one the override layer was shown to reach.

**Every boot runs under a watchdog, not a human wait.** The sequence is boot → pre-flight →
watchdog → cells → stop by id (owner directive 2026-10-26, the `21e5ec6` defect class: a keep-alive
keeps a container "Up" after its serve child died, so a session waits on a boot that will never be
ready). Detach `tools/boot-watchdog.py` next to every launch —
`nohup python3 tools/boot-watchdog.py --endpoint http://<api-rank>:8000 --task-id <literal id>
--node <host> --interval 10 --log ~/benchmarks/<window>/watchdog-<id>.log &` — and record the pid in
the receipt. Endpoint-down with the serve child alive is *loading* (io deltas logged), never dead. A
death the probe **observes** — the child gone after it was seen alive, or a fatal last line in
`/tmp/sparkrun_serve.log` — is stopped on the second consecutive observation (~2 probes at
`--interval 10`), because a crash is an edge, not a duration; a probe that *fails* (`ssh`/exec error)
is `no_probe` and never counts as a sighting, since a loading boot's endpoint is down too and one ssh
timeout must not kill it. `--dead-grace` (120 s) covers only a child that was never found (a serve-pid fingerprint miss), and
`--stall` covers a live-but-frozen child: 600 s of zero io AND zero log growth, which is 4x the 150 s
worst silence measured across the 46 boots that reached healthy (2026-11-03). **There is no `--grace`
any more** — a 1800 s loading window was gating verdicts that only fire on evidence, and it cost an
int8 arm 28 minutes after its serve died at t=98 s. Every check also logs the node's
`mem_avail=<pct>%` and warns (never stops) below `--mem-warn` (8%), and reads the node's own earlyoom
lines for the boot window: a `sending SIGTERM to process … "VLLM::EngineCor"` after the arm's start is
the `earlyoom` verdict and is stopped at once with that syslog line as the evidence, because earlyoom
(`-m 4,1`) leaves the container reading `Up (healthy)` around a dead child. An unreadable log is
`earlyoom=unreadable` and never fails the boot; a kernel `Out of memory: Killed process` line is not
earlyoom evidence. **Pass the bare `<intent>_<launch>` id, not the
string `sparkrun status` prints** — that one already carries the `sparkrun_` prefix the tool prepends,
and a doubled prefix resolves no container; better still, pass `--container` with the name `docker ps`
shows. Since 2026-11-10 the tool prints the container it resolved (`WATCHDOG arm: task=… container=…`)
and **refuses to arm** (exit 4, no stop path) on a prefixed id or a container the node is not running,
because an armed watchdog that cannot see its container stops healthy loads: measured when an ERNIE TP=4
boot was killed by its own watchdog 120 s in at shard 13/128 with 37.3 GiB free. A watchdog log ending in
`nothing captured` followed by `sparkrun stop` is a **failed instrument, not a dead boot** — check the
sampler and the kernel log before recording a verdict. `run-arm.sh`'s readiness loop polls the watchdog's pid as well as `/v1/models`, so a dead boot
ends the arm in one probe instead of waiting out the readiness ceiling (`ARM_READY_TIMEOUT`, 2250 s default; the ceiling is a knob because GLM-753B's own TTR is 2538.9 s, and its rc=4 line names the effective value).
It polls the launcher's pid too: `sparkrun run` announces readiness and then exits 0, so a non-zero exit
before the endpoint answers is the driver's own verdict on a boot it walked away from with the serve still
up (measured 2026-11-10: an ERNIE quartet's rank-0 probe timed out at 1364 s and four containers stayed up
32 min until a human stopped the task). The loop ends there, names the task id and the launcher's last
lines, and the ordinary teardown stops and verifies it — the arm is never left polling a decided boot.

```bash
HOME="$H" sparkrun benchmark performance <recipe> -H <node> --profile benchmarking/<name>.yaml \
  --output out.yaml          # flags: --solo --skip-run --no-stop --fresh --resume --timeout
HOME="$H" sparkrun tune sglang <recipe> -H <host>   # or: tune vllm
```

The RAG lane is hostile to that command — a pooling engine has no
`/chat/completions`, so `llama-benchy` fails its first task and the run ends
`Error: Benchmark incomplete` (measured 2026-10-15). Its ladder is
`sparkrun benchmark pooling <recipe> --profile <pooling profile>` (or `benchmark run`, which
takes the framework from the profile) once the repo's `plugins/` distribution is installed
into the head's sparkrun tool (`tools/README.md` §plugins/);
read `tools/README.md` §pooling-bench.py + §plugins/ before re-deriving which command owns a
pooling number.

Remote GPU work is SSH to `${WOPR_HEAD_NODE}` as `${WOPR_USERNAME}`; run `sparkrun` from
`${WOPR_RUN_FROM_DIR}` with in-progress recipes symlinked from `${WOPR_SRC_DIR}`. Cluster mod
delivery needs `--transfer-mode local` (hidden option; `auto|local|push|delegated|pull`; persist
with `sparkrun cluster update <name> --transfer-mode local`), else the node clones the registry
itself and an unpushed mod is invisible.

**Every sparkrun launch runs from the head node.** The tool may be installed on every node, but only
the head's instance carries the cluster configuration, and the instance that launches a job is the
one that receives its logs — so a launch from a worker runs against no cluster or an anonymous one
and strands that job's logs on the worker. Centralized logs and cluster-aware orchestration are the
reason, not a preference for tidiness. Owner directive, restated 2026-11-16 after the original
capture died with a crashed session; it had already been lost once, which is why the reason is
written down with it.

### Node hygiene — clean up after yourself (a rule)

The nodes are a shared machine set: `$HOME` and `/tmp` on every node are not scratch storage, and this
registry is distributed to third parties. **After a recipe build, boot-test or benchmark campaign,
remove what the session created** — a leftover is anything undocumented, unknown or temporary:

- Delete session logs and ad-hoc output from `$HOME` (`*.log`, `*.out`, one-off output dirs) and from
  `/tmp` on **every** node touched, not just the head.
- Receipts are not leftovers. The documented locations are `~/benchmarks/<lane>-<date>/` on the head
  and `.scratch/<lane>/…` locally, and a receipt a doc cites by name or path stays. **Before deleting
  anything on a node, grep the repo for the basename** — worker-side paths are cited too. The
  2026-10-14 clean-up destroyed the qwen4 argv/memory traces this way; the loss is recorded in
  `attic/qwen4/AGENTS.md`.
- **A path a harness names on purpose is not litter.** `.scratch/q4/capture-serve-argv.sh` writes
  `$HOME/serve_argv/<tag>_<node>.txt` on the *worker* precisely because it outlives `/tmp` reaping, and
  `launch.sh` arms `mem_watch.sh` into `$HOME/mem_watch/` on every run. Such output is citable
  evidence-in-waiting: **harvest it into the receipt root (`~/benchmarks/<lane>-<date>/` or
  `.scratch/<lane>/`) before removing anything**, and never sweep the harness's own directory as
  scratch — that is what destroyed the §19q traces, and the harness is still armed, so the next
  undiscriminating sweep would destroy the replacements too.
- No leftover containers or orphan volumes (`docker ps -aq` and `docker volume ls -q` both empty).
  Remove images for retired lanes, but keep any image a shipped recipe or an `attic/` doc names.
- `sparkrun`'s runtime cache (`${WOPR_USER_CACHE}/sparkrun/runtime-cache/<runtime>/<model_dir>`) is a
  cache, not litter: entries are rebuilt on the next boot. **Triage it by provenance, not by name.** A
  tree records the mods that produced it in its own `modlogs/`, so the owning recipe is identifiable:
  a tree whose `<model>` a shipped recipe names and whose mod set matches that recipe's `mods:` is
  load-bearing; a tree whose model no shipped recipe names — or whose mods match none — is a
  retired/attic variant. `.sparkrun-last-used` gives recency, and **a tree touched in the last ~72 h is
  in use whatever its provenance**. Measured 2026-10-14: ~604 GB of a ~3.1 TB fleet runtime-cache was
  retired-variant material; the ~7 TB HF cache was **not** litter — 63 of 65 cached repo-entries are
  consumed by a shipped recipe or a shipped mod (draft models live in `speculative_draft_model:` and in
  `command:`, not only in `model:`).
- The HF cache is pruned with `hf cache rm model/<org>/<name>` — never `rm -rf` a `models--*` directory,
  which orphans blobs. **Deletion rule (owner directive 2026-10-26): a model may be deleted only when every
  reference to it lives in `attic/` — fully dereferenced by dev, test, and prod.** Concretely, no reference may
  remain in `recipes/` (shipped), `tests/`, `benchmarking/`, `mods/`, `tools/`, or `plugins/`; references confined
  to `attic/` do NOT protect a model. The reference-scan rule stands: `git grep` against the current tree, and
  rebuild the per-host allowlist on every host that prunes — never carry one host's list to another.
- **Traps, all hit on 2026-10-14:** a listing-derived path is relative, so `rm <name>` against the wrong
  `cwd` deletes nothing and still prints success — build absolute paths, capture stderr, and re-count
  (`13 → 1`, not "looks clean"); cache internals are frequently **root-owned** (the containers wrote
  them) so `rm -rf` needs `sudo -n`; and `uv cache clean` removes the archive a pinned
  `_SPARKRUN_COMPLETE` path in `.bashrc` points at — repoint it at `~/.local/bin/sparkrun`.
- After a re-pin or an `attic/` move, sweep `${WOPR_RUN_FROM_DIR}` for dangling symlinks and remove
  them.
- Document what stays as well as what goes: a node file nothing documents is the defect this rule
  exists to prevent.
- **`.30`–`.33` are the fleet's inference ranks; a four-rank measurement reserves free nodes
  automatically, an ordinary single-node job needs no reservation.** **`.30` is a normal worker node, not a controller-only box** (owner, 2026-10-25/26): it
  carries research workloads exactly like every other node. Driving the cluster from it (ssh,
  `sparkrun` launches, config, inspection, log reads) and its BeeGFS mgmtd/storage duties are
  **incidental** — they may never be used to describe it as unavailable, reserved, "controller only",
  "idle as controller", or excluded "by role"; navigating from it says nothing about where it runs
  work. **Leaving `.30` idle while research runs is a violation, not a policy** — an idle node is
  reported as "nothing live (no reservation)", never with a reason. **The one placement constraint is
  memory risk, and it is still not a role** (owner, 2026-11-08, `mad-science/TODO.md` §"Settled
  questions" `#67`): a memory-overrunning TP4 quartet boot runs on `.31`–`.35`, never on `.30`, because
  a global OOM there takes `ssh`, `NetworkManager` and the BeeGFS units — `.30` remains a normal worker
  for every boot that is not that memory-risky TP4 shape. **The lease manager places a memory-risky
  TP4 boot off `.30` automatically** and takes the protected node only under an explicit waiver
  carrying the six live guardrail checks (owner answer 2026-11-11, `mad-science/TODO.md`
  §"Settled questions" under `## Owner round 2026-11-11 — TP>=4 survey`, S2). A waiver is a
  placement proof, never an owner approval or a declared window; the default stands.
  **Superseded 2026-11-11 by the owner's six-machine authorization:** `.30` is usable with guardrails
  rather than excluded, and the six checks plus the accepted risk live in `mad-science/TODO.md`
  §"Settled questions" under `## Owner authorization 2026-11-11 — six-machine fleet, .30 guardrailed` —
  a boot that cannot show them is still refused.
  **This framing has regressed three times (2026-10-24 twice, 2026-10-25/26): sweep it on sight in
  receipts, briefs, lock rows, skills and memory, and correct the wording before anything else in the turn.**
  **If a production workload is
  running on a node, leave it alone and ask; never displace it** (`TP4-BGFS Q2`): a cell on ranks that
  also serve the model the agents run on measures a box answering its own requests, so wait for its
  fence to be released. **Reading is always fine** — `sparkrun status`, `docker ps`/`inspect`, log reads,
  `dpkg -l`, `modinfo`, `mokutil --sb-state` (`Q19`). Constrain the launch so no rank lands on a node
  outside the leased set: name the hosts with `-H` and their real IPs (dot-aliases like `.34` crash
  sparkrun 0.4.2 in `socket.getaddrinfo`).
- **A four-rank boot outside the factory is claimed with a lock file, not a message.** Before booting
  any node, write **`.local/fleet-window.lock`** naming your session, the node set, the claimed window
  and a timestamp; delete it when the window ends. A session that finds the lock must not boot on the
  named nodes — report and wait. Until an agent-chat system exists, this file is the coordination
  mechanism (`TP4-BGFS Q20`). **Changed 2026-11-11 (owner answer S9): a scheduler lease is the only claim for
  any multi-machine boot** — this file is not the sole mechanism, and a session takes a lease
  (automatic for a factory item), or writes this lock for a direct boot, before booting more than one
  node. Leases live in
  autofactoryd (`autofactory fleet reserve/release`); the `.local/` lock rule applies to the
  serving-node checkouts.
  **It lives in `.local/`, not `.scratch/`**: `.local/` is the git-ignored path
  `tools/run-arm.sh` reads for an untracked claim, and it reads `.scratch/` too so an older lock is
  still honoured. **The factory holds nodes without writing this lock**: its claim is a lease in
  autofactoryd's SQLite state (`GET /api/fleet`), so "no lock" is not an idle fleet — read the
  factory's leases before planning onto nodes, and never boot onto a live lease. **A production
  serve is fenced, not merely leased**: a permanent fence in autofactoryd names its ranks, workload
  and reason, holds them until the fence is removed, and is refused by name by every placement path
  and even by `--takeover` — `autofactory fleet unfence` (or `tools/fleet-fence.py release --force`)
  is the only thing that opens the hosts. **A fence may name a shipped recipe** (`fleet fence
  --recipe @littlecedar/<name> --cluster WOPR`): the stored record is the recipe path, the sha256 of
  its bytes and the cluster name, and no commands; the factory derives stop/start/health at every
  use as `-H <hosts> --cluster <name>` (a recipe without a cluster is refused `cluster-missing`,
  because a bare `-H` launch is an anonymous cluster where `skip_fan_out` is unset). The menu is sparkrun's
  own catalog (`sparkrun recipe list --registry littlecedar --json`), never a filesystem scan; a
  catalog failure is `catalog-unavailable` and the board form disables rather than guesses. Any
  drift in that file (missing, `attic/`, or a changed sha256 — every container/model pin lives in
  it) raises `RECIPE IN FENCE WILL BE REPLACED`; the next start refuses `cutover-pending` while a
  running serve keeps running. A recipe change is a **cutover**, never an inline restart: it
  records a replacement and applies `Now` (stop → rewrite → start) or `Next Gap` (after the gap's
  proven stop); `apply_fence_cutover` rewrites the record, audits before/after, and clears the
  pending row. Removing a fence that holds a recipe serve or any non-cancelled gap needs `--force`.
- **`.30` may not be rebooted without owner approval; every other node may be rebooted at your
  discretion** (`TP4-BGFS Q9`). Ranks may be split across any free nodes — the fleet shares one switch
  and one interconnect shape — and a node's controller or mgmtd duty is never a reason to exclude it
  from a rank (`Q8`: `.30` works normally; splitting is free).
- **The RDMA registration wedge is a KHO kernel issue, and `kho=off` fixes it.** On kernel
  `7.0.0-1019-nvidia`, Kexec HandOver (KHO, enabled by default) donates its ~9.3 GiB scratch area to
  the page allocator as `MIGRATE_CMA` pageblocks; when `MemFree` is low (checkpoint reads fill page
  cache and the driver's freed-UMA pool), NCCL's `cudaHostAlloc` buffers land on those pages and the
  NIC's `FOLL_LONGTERM` pin cannot migrate them — `Call to ibv_reg_mr_iova2 failed with error Cannot
  allocate memory` → `NCCL error: unhandled system error`, at `ncclCommInitRank`, rank moving between
  nodes. **The tell is `CmaFree > CmaTotal`** (`CmaTotal: 0 kB`, `CmaFree: ~9.3 GiB`, `grep nr_free_cma
  /proc/vmstat`) — watch `MemFree`, not `MemAvailable`. Fix: `/etc/default/grub.d/99-zz-kho-off.cfg`
  with `GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT kho=off"` (the `99-zz-` prefix and
  the `$GRUB_CMDLINE_LINUX_DEFAULT` expansion both matter — a file that resets the variable drops
  `initcall_blacklist`/`pci=pcie_bus_safe`), then `update-grub` and reboot. Verified 2026-10-24 on
  `.31`–`.34`: CMA pageblocks 9.3 GiB → **0**, and the quartet boot that died at `ncclCommInitRank`
  38 s in got past init. Safe where `kexec_crash_size` = 0 (kdump unused). Warm reboots only clear the
  state temporarily — the reboot's "fix" was really an emptied page cache, which is why the wedge
  always returned. Sources: NVIDIA forum thread 383023 (the `7.0.0-1019` regression, NVES advisory),
  `MiaAI-Lab/DeepSeek-v4-Flash-DSpark-2x-DGX-Spark#259` (KHO root cause, `kho=off`, two independent
  confirmations). **Applied fleet-wide 2026-10-24** (all six nodes carry `kho=off`; `.30` rebooted
  under the owner's apply instruction); power-cycle remains the fallback for a genuinely wedged HCA.
- **A container `memory_limit` is not a memory guard on GB10.** `executor_config.memory_limit`
  (`docker run --memory=`) bounds the container's host-side anon/pinned memory only: CUDA/UVM is
  charged to the node, not to the container cgroup (probe 2026-11-10 — 16 GiB of
  `torch.zeros(device="cuda")` inside an 8 GiB container left `memory.current` at 409 MiB and the
  host pool 17 GiB lighter), so it never replaces earlyoom or the 6.0 GiB `MemAvailable` sampler.
  Rule, pool ceiling and the `--memory-swap` caveat live in `recipes/MECHANICS.md`
  §Container and lifecycle; the verdict is the frozen register row
  `container-memory-limit-bounds-host-side-only`.
- **Never remove containers by list expansion on a shared node.** `docker rm -f $(docker ps -aq)`,
  `… | xargs rm -f` and `docker container prune` delete every container on the node, ours or anyone
  else's, stopped or running — the same class of mistake as a blanket `git checkout` on the head, and
  measured on `.30` at 04:16 and 04:18 ET (08:16 and 08:18 UTC) on 2026-10-22. Remove only ids you
  created and can name, and prefer `sparkrun stop <task-id>`, which cleans up the launcher's own
  containers.
- **One owning session per in-flight transfer on a shared node.** Verify ownership with
  `ps -o pid,ppid,lstart,args` before signalling any pid: a session with no ownership of an
  in-flight body copy killed a foreign `rsync` on `.34` (2026-10-22, 04:0x ET), dropping it
  390 GB → 307.2 GB (~83 GB); a queued resume over the RoCE rail then completed it (2 streams,
  646–751 MB/s, 57 entries byte-identical to `.31`). While a RoCE copy is on the critical path,
  address rail IPs (plane-A/plane-B) — **never management addresses** — and note the incident's
  own correction: the original copy had run over the management NIC (`enP7s7`), not a rail.

**Bodies above 60 GB are node-local, never staged on the head — superseded 2026-10-24.** The rule
existed because the control's root disk had to hold a staged body before it was handed to a runner:
a body larger than 60 GB was downloaded on the target node
(`HF_HOME=~/.cache/huggingface hf download <repo>`) or copied node-to-node from a node that already had
it, and launched with `--offline`, leaving the control's staging path for bodies ≤ 60 GB. Measured
2026-10-22: two staged bodies drove the head to 24 GB free. **With the HF cache on the BeeGFS pool there
is no per-node body to stage or fan out**, so the head is out of that path entirely
(`mad-science/BEEGFS-REPORT.md` round-5 addendum); the rule's history stays here because the free-space
observations are still true of the head, which every concurrent session shares.

**An image is protected by any tree reference, and the allowlist is rebuilt per host.** An image stays if
its `RepoDigest` — or its `repo:tag` — appears anywhere in `recipes/`, `attic/`, `mods/`, `tools/`,
`benchmarks/`, `plugins/`, `mad-science/` or `tests/`, **including `container:` pins inside a recipe's `defaults:`
block, not only an `image:` in prose**; regenerate that list with `git grep` against the current tree on
every host that prunes, and never carry one host's list to another. Measured 2026-10-22: the head
clean-up deleted `vllm/vllm-openai:v0.32.0@sha256:befccf0e…` (image `4ceb6c60eed2`) as unattributed
because the match ran on image ID/`RepoDigest` against a list built from `image:`-style lines while the
live citation was a `container:` pin — `recipes/media/qwen-image-2.1-turbo-7b-bf16-diffusers-script.yaml:19`
and `recipes/explore/poolside-laguna-xs-2.1-nvfp4-dflash-vllm.yaml:7`. It has since been re-pulled **by
digest** on the head and re-tagged `vllm/vllm-openai:v0.32.0` (`RepoDigest` verified `befccf0e…`,
24.4 GB), so it is present: do not conclude the head is missing it by accident.

**Never `git checkout`, `git restore`, `git reset` — or a `for f in $(git diff --name-only)` loop — in a
serving-node clone.** A checkout there rewrites files another session may be writing: a blanket
`git checkout HEAD -- $f` loop before a `pull --ff-only` destroyed uncommitted item text on 2026-10-22.
If a pull is blocked by a dirty file, leave it dirty and report it; commit here with explicit pathspecs
and push.

**Never `git add` in one command and commit in another.** The shared index accumulates other sessions'
staged entries between them, so the commit publishes work whose message does not describe it — measured
twice in one session: `eb2ba94` swept 24 staged `recipes/{explore,decision} → recipes/media/` renames and
`56240cf` swept 33 already-staged foreign paths. Commit in a single command that names the paths —
`git commit -m "<msg>" -- <paths>` or `git commit -o <paths>` — so only those paths are taken. If the index
already holds entries that are not yours, neither clear nor include them: stage your own hunks only (a
filtered `git apply --cached`, or the throwaway `GIT_INDEX_FILE` + `write-tree`/`commit-tree` route) and
check `git diff --cached --stat` immediately before committing. Never revert or force-push another
session's misattributed commit: the bytes are intact, and rewriting shared history is worse than a wrong
message.

**A temp-index commit's `GIT_INDEX_FILE` must not outlive the command that needs it.** Use the prefix
form — `GIT_INDEX_FILE=/tmp/idx git commit-tree …` — or `unset GIT_INDEX_FILE` before any suite run and
before switching to another repository. The export stays in the session shell, so later `git` reads in an
unrelated clone and suite fixtures that call `git init`/`git add` silently use the wrong index. The
symptom is a count that disagrees with `git ls-files`, a phantom fixture path inside a census, or
git-based guard failures that vanish in a clean clone — measured 2026-11-08, three sessions in one
afternoon, twice as five failures and three errors against a tip that was green.

**`fatal: unable to read <blob>` is a stale index entry, not a dead repository.** A synced `.git/index` can
reference an object that never arrived, and then every `git status` dies. Rebuild the index from HEAD with
`git read-tree HEAD`: it rewrites the index only, so the worktree and every uncommitted edit survive. Do not
`reset --hard`, and do not restore from a backup.

**On GB10's unified memory, `--gpu-memory-utilization` at or above 0.9 leaves less host headroom than
earlyoom requires, so any benchmark load kills the engine by design.** earlyoom on the fleet runs
`-m 4,1 -s 100,95 --prefer (vllm|VLLM|sglang|llama-server|…|python3|python)`: at 4% MemAvailable it sends
SIGTERM to the engine, which logs `trigger received signal=SIGTERM` and exits while the container stays
Up and the keep-alive keeps it "running". At util 0.90 the engine reserves ~109 GiB of the 121.69 GiB
pool, so the 4% line is crossed by ordinary traffic — measured 2026-11-20 on `.30`, four kills
(`2026-11-20T14:04:39`, `14:15:23`, `16:39:51`, `16:57:28` local in `/var/log/syslog`, tasks
`ed290cbd6792ca7c_fcf1d68fc7df`, `…_6cf4ae334127`, `…_b6b6871fabd8`). **earlyoom writes to
`/var/log/syslog`, not journald** — `journalctl -u earlyoom` and `journalctl -t earlyoom` both read
empty, which is how an earlyoom kill sat recorded as an "unattributed SIGTERM" for a day. Keep at least
0.1 of the pool free (util ≤0.78 on a 121.69 GiB node, 0.75 where the window fits) or record in the
recipe why the arm needs more.

## Code Conventions & Common Patterns

**Prose is American English — always `license`, `licenses`.** Never the British `-ce` noun form. It applies to
every tracked word this registry writes: READMEs, lane docs, `mad-science/` notes, recipe comments and
`description:` prose, and `attic/` archives (they ship to third parties too). Identifiers are exempt —
keep a repo id's own spelling (the LTX release id `ltx-2.x-community-license-agreement`,
`SPDX-License-Identifier` headers, a card's `license:` field) exactly as its owner wrote it.

**The status board is the autofactory work DAG (`http://127.0.0.1:8420/board/`); `mad-science/STATUS.md` (frozen 2026-12-03, archived in `autofactory-temporal/docs/legacy/mad-science-queue/STATUS.md`) is its frozen last tick.** Every entry carries its evidence and date, never a
paragraph — the context belongs in the lane doc the row cites. **Production workloads are protected and
ignored by the board (owner directive, 2026-10-28):** a production serve is never an `In flight` row
and is never counted by the census — the census counts *research* containers only and says so, so a
protected serve must not be listed as work in progress nor inflate a container count.

**Owner questions are `awaiting_approval` items in autofactory — the unresolved ones — and settled
ones in `mad-science/TODO.md` §"Settled questions".** Owner directive 2026-11-22: an owner input is
a row — the question in `title`, the options and the answer procedure in `spec`, and every item that
needs the answer joined to it by a dependency edge (`autofactory queue deps add <ask> <item>`), so
the scheduler refuses a production item whose blocker has not reached `done`/`retired`, and
`queue reassess <ask> --stage done --status done` clears the chain. Every work item is an autofactory
item in a visible stage — `support/backlog` (idea), `support/researching`/`authoring` (an owner
preparing it under a claim), `production/fit_assessment` onward (prepared, gated, measured) — and a
production item that reaches a measured stage without its upstream gates clear is refused by
autofactory's own state machine. Since **2026-12-06 the live record is autofactory**
(`autofactory/`, board and `export --format md`), now superseded by autofactory-temporal;
`mad-science/queue.json`, `queue.schema.json`, `QUEUE.md`, `REGISTER-DESIGN.md`, `STATUS.md` and
`import-legacy-20261206.json` are **frozen provenance**, archived in
`autofactory-temporal/docs/legacy/mad-science-queue/` since 2026-12-25, and the register tooling is
deleted — do not restate a frozen field or transition rule in prose. `TODO.md` is a frozen archive holding item
text as evidence, its `# DECISIONS` block the decisions already taken, and §"Settled questions" the
answered rows moved there verbatim. `mad-science/QUESTIONS.md` is an **index** of the numbering
(`#1`–`#89`) plus the five asks migrated to autofactory, so a citation such as `QUESTIONS.md #9`
still resolves. A question never stays buried in a lane README, a board cell or a commit body — it
either lands as an `awaiting_approval` item or it does not exist. An item the owner answered keeps
its answer, so the question is not re-opened.

### Documentation zones (a rule)

The tree's documentation is three zones with different obligations, and the zone is decided by path,
not by intent:

| zone | paths | obligation |
|---|---|---|
| **live** | `recipes/`, `mods/`, `tools/`, `benchmarking/`, `tuning/`, `plugins/`, `autofactory/`, and the root files | describes the tree as it is now |
| **frozen** | `attic/` | provenance, frozen at its date; never updated to match a later tree, never pruned for being out of date |
| **ledger** | `mad-science/` | working notes and receipts; append then retire, and never the source of a *current* fact |

Journal/work docs (`*JOURNAL.md`, `*-WORK.md`, `.local/`) are git-ignored and outside all three.

Rules that follow:

- **A global count is derived, never remembered.** `tools/doc-census.py` counts the three facts that are
  exactly derivable — tracked recipes, test modules, benchmark profiles — and
  `tests/test_doc_hygiene.py` fails when `AGENTS.md` or `README.md` states one the tracked tree
  contradicts. Fix a stale number with `python3 tools/doc-census.py --fix`, not by hand; the same
  command derives the suite total by discovery under the project venv and rewrites both statements,
  printing the number and each line it changed. `SuiteTotal` in that same module still fails a stale
  one, so only what a run alone can produce (`validate --strict` findings, the skip count) is a dated
  snapshot, and only that is deliberately not checked.
- **A second restatement is a drift bug.** Link the doc that owns the fact instead. Lane-scoped counts
  ("15/15 pass") are a different claim and are not checked.
- **The root README index must be clickable.** A path or resource it names links to a tracked file in
  this repo or a public URL, and a host-private path (`~/…`, `.scratch/…`, `/mnt/…`, `/cache/…`) is
  never a bare pointer there. A lane README is where a receipt path belongs: §Node hygiene requires a
  cited receipt to stay, so a lane doc may carry `~/benchmarks/…` or `.scratch/…` as provenance, and
  the root README links that lane doc instead of quoting the private path.
  `tests/test_readme_links.py` enforces the root README's link targets and its absence of bare
  private paths; its `README_FILES` constant is where a lane README is added if that is ever wanted.
- **Trial `zz-` probes never appear in the root README.** They stay in `recipes/` and their lane
  docs; `tests/test_readme_links.py` fails when a `zz-` row, link, or mention lands in the
  customer-facing root index.
- **A retirement removes the root README entry automatically.** `autofactory.readme_index` removes
  the retired arm's row, footnote, and orphan links in the inclusion retire PR and in support
  authoring (single or batch retirement); `tools/recipe-conservation.py` refuses a retirement that
  leaves one in the root README (`--fix-readme` repairs locally).
- **A dated snapshot belongs in the ledger or `attic/`.** Updating a live doc with a past measurement
  makes it read as current.
- **A session closes in the ledger, not in a commit body.** Every session appends a close-out to
  `mad-science/SESSION-RECORD.md` — what landed, what was decided, and what remains — instead of
  leaving its history only in commit messages. A body explains one change; it cannot say what was
  tried and abandoned, or which question is still open.
- **Pruning is a decision with evidence, not a tidy-up.** `python3 tools/doc-census.py` prints the
  per-zone census (files, lines, largest docs) so "how much is there?" costs one command; a doc leaves
  the tree when its content is archived or contradicted, and `attic/` is where archived content goes.
  A doc that nothing *names* is not therefore dead: a mod `README.md` is read by adjacency to its
  `run.sh`, so a path-reference count reports that set as unreachable (measured 2026-10-31) and is
  never a pruning reason on its own.

### Recipes

- **Name = filename minus `.yaml`; a `name:` key is banned.** The v1 topology keys are deprecated:
  `mode` is derived from the node range, `solo_only`/`cluster_only` rewrite it, and all three draw
  `deprecated-topology` when written (one straggler:
  `recipes/qwen3/qwen3.8-27b-nvfp4-dflash2-sglang.yaml:8`, `cluster_only: false` — a no-op, so delete
  the key). Use `min_nodes`/`max_nodes`.
- Filename grammar `<model>-<size>-<quant>-<feature>-<runtime>[-<backend>].yaml` is followed loosely.
  The only backend suffix is `-b12x`; `zz-` marks a non-shippable probe arm; versions keep their dots
  (`qwen3.8-`, `deepseek-v4.1-`). File by **model family**, not filename prefix — `qwen3.8-flash-next-*`
  lives in `recipes/qwen4/`; contributor prefixes (`eugr-`, `ursuciprian-`) exist only in `attic/`.
- **A measured-rejected arm is retired.** Once a lane's record gives an arm a negative measurement
  verdict (lost its selection on a measured axis, a kernel refusal, a negative result), its recipe
  leaves `recipes/` for `attic/<lane>/` with its receipt reference, and the lane doc keeps the verdict.
  `recipes/` holds live arms, controls and probes still under test only. A control is not a rejection —
  it stays while its treated pair is live and retires with it.
- `{model}` in `command:` resolves to the prepared in-container snapshot path on a launch
  (`sparkrun/models/runtime.py:45-46`), so prefer it for the model argument. Some shipped arms hardcode that
  exact path instead (the decision JEV pair and the Poolside Laguna pair), which the launcher
  validator accepts when it matches byte-for-byte (`sparkrun/models/runtime.py:86-87`); either way the served
  id comes from `--served-model-name {served_model_name}`, never from `{model}`. No host bind-mount
  paths — ship a mod (`volumes:` appears in no tracked recipe).
- Pin the checkpoint with top-level **`model_revision:`** (every tracked recipe, re-measured
  2026-11-20), never `revision:` — an
  unknown top-level key is silently absorbed into `runtime_config` and does nothing (the labquant lane
  records the defect: `recipes/qwen4/README.md` §"Pin key trap", `attic/qwen4/AGENTS.md`).
- **`description:` is a top-level key**, never nested under `metadata:` — sparkrun reads the top-level
  form and folds it back into metadata on export (the shipped set moved 2026-10-18; `attic/` stays
  frozen), while `recipe list`/`search` read only the top-level form
  (`sparkrun/core/recipe.py:2744`). Do not move `maintainer:` with it: the constructor reads that one
  metadata-only (`sparkrun/core/recipe.py:1261-1262`).
- `runtime:` may be inferred from a `command:` hint (one recipe omits it). Digest-pin `container:`
  when the lane depends on exact upstream code.
- Update the root `README.md` (index + emoji flag table: ✨ official, 🌲 lcg_favorite, 🚀 fast, 🚚
  large_context, …) when adding a shipped recipe, and the lane's `README.md`, keeping design and
  research prose in `attic/<lane>/`.
- **Non-commercial weights ship as eval-only arms.** An arm whose weights carry a non-commercial or
  otherwise restricted license may land in `recipes/`, presented as **eval-only** rather than as a
  production default. Two things are then mandatory: the license banner in the recipe itself (the `#`
  block drama-3 and the Qwen-Image script arm carry) and an explicit non-commercial note where an
  operator reads it (the recipe's `description:` and the lane `README.md`). The precedent is
  `fishaudio/drama-3` and the Qwen Research License image arm; the ruling that opened the class is
  `mad-science/QUESTIONS.md` `#11` (owner, 2026-10-22), so a *new* license class still goes to that
  register first — this paragraph permits eval-only shipping, it does not decide whether a given
  license allows it.
- **Prefer a 4-bit-class quantisation over BF16.** Prefer a compressed 4-bit-class quantisation
  (modelopt NVFP4, EXL3 ~4 bpw, MXFP4) over a BF16 checkpoint whenever the model's own or a
  reputable community variant exists, because the fleet is GB10 and its decode path favours 4-bit
  weights. A BF16 arm ships only as an explicit quality control beside a 4-bit arm, and the
  recipe/lane text says which it is. If no variant exists, say so with the search date.
- **Upgrade a shipped arm instead of adding a sibling.** A minor improvement — a loader, an engine
  flag, a pin — lands in the original recipe once a paired measurement proves it, so the shipped
  name keeps tracking the best known configuration. A new file is for a different model, shape or
  quantisation, never for the same one again.
- **Every `-weightless` recipe serves two names and proves both separately (a rule).** A
  `-weightless` recipe must declare a stock `served_model_name` and a distinct steered name
  (`steered_model_name`, `weightless_model_name`, or `WEIGHTLESS_STEER_MODEL`), name both in its
  `description:` and lane docs, and before shipping carry pre-shipping evidence that runs the full
  throughput ladder and full quality suite (`contract`/`house`/`needle`/`bfcl`/`hard`) separately
  against **each** served name plus a refusal suite (unsafe requests and a benign control) for
  **each** name, recording outcomes and anomalies. Receipts/results for both names are required;
  mixed co-batched traffic alone or a single-name suite is not evidence for the other name.
  Autofactory's `performance_assessment` enforces this for `-weightless` recipes
  (`autofactory/autofactory/pipeline/perf.py`, `autofactory/autofactory/benchmarks/receipts.py`),
  and `tests/test_weightless_recipes.py` guards the declarations and lane docs.

### Published artifacts must be public (a rule)

**Anything this repo publishes to GitHub Packages is PUBLIC — not `internal`, not `private`.**
That is the point of the registry: a public record of recipes and research that a third party can
actually run. An `internal` package is a defect even though it looks harmless: any GitHub account
can pull it, so it passes every check a fleet node can perform while failing the only one that
matters.

Measured 2026-10-29: the shipped ds4 image sat `internal` after its first push and every
fleet-side probe passed, because those hosts hold credentials. The honest gate is anonymous and
takes two calls — the registry will not mint a pull token for a non-public package:

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  'https://ghcr.io/token?scope=repository:littlecedar/<package>:pull'   # 200 public, 401 not
DOCKER_CONFIG=$(mktemp -d) docker manifest inspect \
  ghcr.io/littlecedar/<package>@sha256:<digest>                        # no creds in that config
```

**This is enforced nightly, not remembered.** `tools/refresh-sweep.py` mints an anonymous pull token per ghcr repo (`ghcr_token`, `:349-357` — it raises `FetchError` when the registry returns no token) and resolves every `ghcr.io/…@sha256:` container pin through it (`classify_container`, `:593-678`). A non-public package therefore becomes a `container-unresolvable` row, and `run()` escalates any `-unresolvable` class to **exit 2 → `sweep-broken`** on the pin-drift issue. Measured 2026-10-29 after the flip: all four repinned ds4 arms classify `container-current` with their pinned digests, which is the same evidence as the two-call probe above.

Changing visibility needs `admin:org` (a `write:packages` token gets `404 Not Found` from
`PATCH /orgs/<org>/packages/container/<package>`, which is GitHub masking the permission failure),
or one click at `https://github.com/orgs/<org>/packages/container/<package>/settings`. Push the
label `org.opencontainers.image.source=https://github.com/littlecedar/sparkrun-recipe-registry` so
the package links to this repo and is findable from it.

### One package per image lineage (a rule)

**Never ship a new container image package unless it is a distinct lineage from every other
image.** Every `ghcr.io/littlecedar/<package>` must have its own image graph — a different base,
engine or build recipe. A variant, rebuild or derived image of an existing lineage gets a new tag
on that lineage's existing package (the consolidated family package for that engine), never a new
package name. The package name carries the lineage; the tag carries the build.

### Recipe comments

**A recipe is a runnable artifact, not a research record — and its comments are no exception.** A
shipped recipe's `#` comments are stripped to a minimum: a comment survives **only if it is crucial to
a surprising, novel, or confusing property of that recipe** — a knob interaction, a silent-failure
footgun, a required ordering or pairing, a client contract the value itself does not show.

Test to keep one: *would an operator who knows sparkrun but not this model get this wrong without the
note?* If yes, keep it to one or two short lines, immediately beside the value it governs. Anything
else — history (dates, boot IDs, commit hashes), measured numbers, A/B narratives, provenance or
"why we chose it" essays, alternative-arm comparisons, cross-document references, general
model/engine exposition — does not belong in the YAML; move it to the lane:

- **Recipe-relevant but not crucial** (how to run or configure the arm: a knob's effect, a required
  mod pairing, a client-side contract) → the lane's `README.md`, under that recipe's section.
- **History and evidence** → the lane's attic, `attic/<lane>/AGENTS.md`, under a
  `## Recipe comment archive (YYYY-MM-DD)` heading, keyed by recipe filename.

```yaml
# KEEP — a surprising property an operator would get wrong:
  max_num_seqs: 48   # the mamba state pool silently clamps this; the literal is not the granted
                     # concurrency (grep "capped to" in the serve log)
  cpu_mask: 5-9      # GB10 big.LITTLE: 5-9/15-19 are the fast cluster; do not span clusters

# MOVE — history/evidence, not a property of the value:
#   "measured 2026-09-19, 8 boots interleaved, ratio 1.213 [1.156,1.279], pooled +22.5%…"
#   -> the lane README (if it explains running the arm) or attic/<lane>/AGENTS.md, with its receipt
```

Guards strip whole-line comments before matching, so stripping is guard-safe; they *do* assert on
`metadata.description` prose, which must stay accurate and is not a comment. A `#` mid-command would
truncate the launch line at the shell, so comments stay out of a folded `command:` block — with one
tracked exception: the qwen3 TensorFold arm's *terminal* in-fold comment
(`recipes/qwen3/qwen3.8-27b-mlx4bit-tensorfold-sglang.yaml`), which must name `--served-model-name`
because sparkrun skips its own flag append only when that text already appears in the rendered command
(the comment is line-terminal, so the shell swallows it). The ds4/ifm `test_no_hash_inside_command_block`
guards are lane-scoped, not repo-wide. Archived recipes under `attic/` are frozen provenance: leave
their comments verbatim.

### Mods

- **`mods/` holds shared mods only** — a mod used by ≥2 lanes. A mod relevant to a single lane lives
  in that lane's directory, `recipes/<lane>/mods/<mod>/`, and MUST be referenced **unscoped** as
  `mods/<name>`: sparkrun resolves it adjacent to the recipe (`core/mods.py` rule 2). `@littlecedar/mods/<name>`
  is broken there — a `@registry/` ref resolves only from the registry clone's top-level `mods/`.
- **Copy `mods/mod-template/run.sh`** — there is no shared library, because sparkrun ships only the
  mod's own directory (`mods/common.sh` would not exist at launch). Keep the SPDX header
  (`AGPL-3.0-or-later`; one Apache-2.0 port from a contributor) and `set -euo pipefail`.
- Harness: `MOD_NAME`/`MOD_DESCRIPTION`/`MOD_MAINTAINER` exports; `MOD_TIMEOUT` (default 180),
  `MOD_CACHEDIR` (`/cache/runtime`), `MOD_LOGDIR` (`/cache/runtime/modlogs`), `UV_LINK_MODE=copy`,
  UID/GID inferred via `stat -c '%u' /cache/runtime`, `reown()`, `log`/`log_var`/`log_cmd`, log
  rotation (prior run gzipped). All knobs are `${VAR:-default}`. `MOD_TIMEOUT` is the mod's own
  deadline, not the hook's: a `pre_exec` entry is bounded by `hooks.timeout_s` (default 3600) or its
  own entry `timeout:` (`timeout: 0` = unbounded). The hardcoded 600 s kill this note used to
  describe was real on 0.4.2-alpha and is gone in 0.4.3
  (`sparkrun/orchestration/hooks.py:181-187`, upstream issue #326).
- **Fail closed.** Unknown state → `die`, never a quiet default. Assert numeric contracts
  (`EXPECTED_NARROW = 72`, …) and refuse to patch when anchors are missing rather than guessing.
  Verify a mod's effect from the artifact it wrote in the runtime cache, never from its log or exit
  status.
- **Idempotence from content, not timestamps**: read markers/sentinels or `--check` the real
  artifact. Writes are `tmp` + `os.replace` (restore original owner/mode); `unlink` a symlink before
  writing, because writing through one rewrites the node's HF snapshot.
- Do not import the runtime engine from a pre_exec mod: `import sglang` triggers flashinfer JIT,
  which writes root-owned build artifacts under `/cache/runtime`, and the uid-1000 server then dies
  at launch with `PermissionError` on every later boot until `sudo chown -R 1000:1000` the runtime
  cache. Locate target files by filesystem search; a fetch that can outlive the 600 s hook timeout
  must detach.
- `pre_exec` runs once **per node** against one shared host-mounted dir, so a mod that writes a
  config file and deletes it after use (a self-deleting workaround) splits the group: the first node
  gets the override, every later node the default — a numerical mystery, not an error. And a bash
  helper (`warn`/`die`) is invisible to a `python3 - <<'PY'` heredoc (own scope), while `set -euo
  pipefail` aborts the whole mod if `find` hits a nonexistent dir — `mkdir -p` first.
- Cache hygiene is point-of-use `posix_fadvise(DONTNEED)`, not a node-wide `drop_caches`: under
  sparkrun's rootless default `/proc/sys` is read-only and a naive drop silently does nothing (the
  shipped fix is `mods/drop-caches/`, which fails closed; see its README for the redirect-order bug).
- New mods get a `README.md`, and a guard test when the mod makes a safety claim
  (see `tests/test_drop_caches_mod.py`).

### Evidence-grade *lane* prose (do not "tidy" these)

The `VERIFIED`/`LIKELY`/`SPECULATIVE` vocabulary, upstream citations at `file.py:line` against a
pinned commit, dates on hardware claims, measured numbers with provenance, and negative results
belong to the **lane's** documentation — `recipes/<lane>/README.md` and `attic/<lane>/AGENTS.md` (the
recipe-comment archive) — not to the recipe YAML, which keeps only the crucial set above. Tidying
them as noise, or writing a confident claim with no citation, violates the main convention. Recipe
prose documents forbidden strings, so any text-scanning guard must strip whole-line comments before
matching.

### Git, secrets, and the second writer

- Commit subjects: imperative, capitalized, no trailing period, backticked identifiers, **20–100
  characters** (typically 60–90), and no Conventional Commits (`feat:` / `fix(scope):`) or
  WIP/fixup/squash prefixes. Bodies are multi-paragraph prose (**≤72 columns**, one blank line
  after the subject): what broke → mechanism cited to `file.py:line` or a boot ID → what changed →
  what is (and is not) verified → pointer to the evidence doc. No trailers.
  This is enforced, not advised: `.githooks/commit-msg` is the rule, `tools/push-gate.py` runs it
  over every commit being pushed, autofactory runs it on every message it composes
  (`autofactory/autofactory/workspace.py:commit_and_push`), and a PR body must fill
  `.github/pull_request_template.md` or `pr-body.yml` fails (`tools/check-pr-body.py`). `git config commit.template .gitmessage` and
  `git config core.hooksPath .githooks` install the template and all three hooks in your own clone;
  the template is the reminder, those checks are the mechanism. `tests/test_pre_commit_hook.py`,
  `tests/test_commit_msg_hook.py`, `tests/test_check_pr_body.py` and `tests/test_push_gate.py` pin
  what each one rejects.
- PR bodies follow `.github/pull_request_template.md`: `## What and why`, `## Mechanism`
  (`file.py:line`), `## Verification` (the commands and their results), `## Risk and rollback`,
  `## Not covered`, `## Checklist` with at least one ticked item. An empty Verification or
  placeholder text fails the job; Dependabot/Renovate PRs and `merge_group` skip it.
- PRs target `main` from `<contributor>/<kebab-topic>` forks; upstream syncs land as
  `Merge branch 'spark-arena:main' into main`.
- This working tree is shared with concurrent sessions (**a live second writer**): `git add` explicit
  pathspecs only — never `git add -A`, directory adds, or bare globs — and review `git diff --cached
  --stat` first.

Nothing snapshots uncommitted work in this tree, so an overwrite of an uncommitted file is neither
traceable nor recoverable: journal work under `.local/` or the `**/*-WORK.md` forms and commit real
work promptly, rather than relying on file history to return it.

Nothing writes register transitions on the head any more: the queue/board are frozen and the factory
runs on the workstation, with its state in SQLite there.

**Never run `git worktree add` from the shared clone**: it writes `[core] worktree = …` into the
shared `.git/config`, after which every git command in every session dies on `fatal: Invalid path …`
until that line is deleted — use `git clone --no-hardlinks <repo> /tmp/<dir>` for a throwaway
checkout, or `git archive HEAD | tar -x -C /tmp/<dir>` when only the tree is needed.
A stale registration is harmless — `git worktree prune` clears it — but a live one means another
session's scratch checkout shares this object store, so prune the metadata and never delete the
directory to force it.

**The per-session checkout is `tools/agent-worktree.py`.** `tools/agent-worktree.py new <slug>`
cuts `agent/<slug>` in a worktree under `${XDG_CACHE_HOME:-~/.cache}/omp/worktrees/<slug>` from a
bare mirror it refreshes, and prints the `cd`; `list`, `path <slug>` and `rm <slug> [--force]`
round it out, and it never opens this clone for write. `tools/shared-clone-guard.py` is the
detector: it exits non-zero when this clone is off `main`/`master` or dirty, so a session whose
start is wrong is caught by a command rather than by the next reader. A change lands by pushing
`agent/<slug>` from that worktree.

**A named path is the worktree's content, not yours.** `git commit -- <paths>` publishes whatever is
*in the file* at that moment, so if two sessions edit the same file in overlapping turns, whoever
commits first takes the other's half-finished edit and ships it under their own message. Measured
twice on 2026-11-04: `ab82517` swept a pooling-receipts paragraph into a commit whose subject is
about serve-log capture, and `8038ad1` swept a peer's second update of
the then-tracked `mad-science/queue.json` (archived in `autofactory-temporal/docs/legacy/mad-science-queue/queue.json`). No bytes were lost and no history was rewritten in either — the damage is
a commit whose message does not describe its content, which is how a later reader concludes the
wrong thing about why a file changed. That is why this outranks tidiness: the commit subject is the
only index most readers use, so a swept hunk makes a *correct* tree read as an *incorrect*
explanation, and the next session re-derives work that is already done. Mitigations, in order:

- Serialise writers per **file** (not per directory) when dispatching parallel work.
- Check `git status --porcelain <paths>` immediately before committing, not after.
- When a file must be shared, use the throwaway `GIT_INDEX_FILE` + `write-tree`/`commit-tree` route
  so the commit carries only your hunks.
- Journal/work docs are git-ignored by design (`**/*JOURNAL.md`, `**/*-WORK.md`,
  `**/*-WORK-ARCHIVE.md`, `.local/`) because they hold internal IPs and this registry is distributed
  to third parties. Never `git add -f` them; keep hostnames/IPs out of tracked files.
- **That rule now covers history as well as the tree.** The tree was masked on 2026-10-20, and the
  history was rewritten on 2026-10-22 (`aac85ec` → `240ecd6`, 849 commits, force-with-lease): the only
  address literals left in the repository are **7 by-design ones** (a published HLE question, a planted
  detector control, and the hygiene guard's own pattern plus four controls). Two consequences for a
  contributor: `tests/test_tracked_address_hygiene.py` fails the gate on any RFC1918 or head-hostname
  literal in a tracked file that is not on its path-keyed exemption list, and on any tracked line that
  names a node other than `.30` as the head (`attic/` is frozen provenance and keeps its own past job
  heads). Also, **every commit SHA changed in the rewrite** — a SHA cited before 2026-10-22 resolves
  only against `/tmp/purge-backup/pre-purge-mirror.git`, so cite the rewritten one.

## Important Files

- `.sparkrun/registry.yaml` — registry manifest (`littlecedar`; the `eugr` fallback registry comes
  from sparkrun itself, not from here).
- `pyproject.toml` — static `[project]` metadata for the managed-plugin manifest in
  `plugin.toml`: a `sparkrun` range that `[tool.uv] exclude-dependencies` keeps out of this
  venv, and jinja2 in the dev group; no `[build-system]`, and `[tool.uv] package = false`
  keeps the checkout non-installable.
- `mods/mod-template/run.sh` — authoritative mod harness.
- `README.md` — recipe index and flag taxonomy; `attic/<family>/AGENTS.md` carry lane
  state, constraints, and runbooks (e.g. `attic/qwen4/AGENTS.md`, `attic/ds4/AGENTS.md`).
- `benchmarking/README.md` — profile index plus the measurement rules learned expensively:
  printed `tg t/s` is an aggregate across streams, results must be read from `runs/*.json`
  (the printed table has no header and shows only the decode row), selecting the phase via
  `is_context_prefill_phase`, and every benchmark requires cold → fixed explicit preheat →
  warm working-condition passes with warm primary.
- `tools/README.md` — tool index (`tools/` holds 30 stdlib scripts as of 2026-10-30; `safe_text.py`
  added 2026-10-07, the
  standard-suite trio 2026-10-15, `refresh-sweep.py` 2026-10-22; the three before `safe_text.py`
  describe behaviour and caveats only — this repo records measured results next to the arm that
  produced them, e.g. `attic/qwen4/status/*.md`), plus §plugins/ for the out-of-tree pooling
  `BenchmarkingPlugin` that lives in `plugins/` — including why a registry cannot ship one and the
  exact command that carries a pooling number.
- `.local/CONFIDENTIAL.md` — git-ignored definition of the `${WOPR_*}` variables these docs refer to.

## Runtime/Tooling Preferences

- **Python ≥ 3.12 via `uv`** (local venv is 3.14.7, uv 0.12.23). Run Python as
  `uv run python -B ...`. The venv's only install is `jinja2` (a dev-group wheel for the one
  template-rendering test, so `uv sync` needs no C toolchain); the root `sparkrun` requirement
  is managed-plugin metadata that `[tool.uv] exclude-dependencies` keeps out of the venv.
- **`sparkrun` 0.4.4** is the installed build (read 2026-12-07; `sparkrun --version` printed
  0.4.4-alpha+gd4f8e82; re-read 2026-12-09 on the develop-next alpha pinned at
  `9ea262869bfce5fbfc069b3dc363b26e46d74fc9`: `sparkrun --version` prints 0.4.4-alpha+g9ea2628 and
  `tests.test_mechanics_cites` passes 4/4 under it, so the cites still resolve — a version line,
  not a drift defect), on PATH outside uv (`uv tool install sparkrun` if
  missing); all invocations require the `HOME="$PWD/.local/sparkrun-home"` override. Boot and
  benchmark receipts here were measured on 0.4.2-alpha+g36d8a44. Schema citations in
  [`recipes/MECHANICS.md`](recipes/MECHANICS.md) are line numbers in that installed package,
  re-derived for 0.4.4 on 2026-12-07 — a later upgrade can move them, so re-grep before trusting a
  cite; a cite outside that list still carries 0.4.0-alpha+g29f53fb numbering until it is re-derived.
- **No npm/node tooling.** `package-lock.json` is a 6-line empty stub and no `package.json` exists —
  never run `npm`.
- **Five workflow files (four triggered), no pre-commit, no formatters or linters.**
  `.github/workflows/` holds `gate.yml` (the gate below, on push to `main`, on every PR, and by
  `workflow_dispatch`), `pr-body.yml` (the PR-description check, on `pull_request` types
  `opened`/`synchronize`/`reopened`/**`edited`** — `edited` is absent from the default event
  types, and splitting it out keeps a description edit from re-running the suite; the body check
  is a *required* check, so its per-PR concurrency queues the newest run instead of cancelling the
  in-flight one, which would leave the head `BLOCKED` with `pr-body: CANCELLED`),
  `refresh-sweep.yml` (nightly pin/recipe drift sweep), `llamacpp-engine.yml` (weekly upstream
  llama.cpp report plus the three arm64 image legs) and `llamacpp-build.yml` (the reusable
  `workflow_call` those legs call; it has no trigger of its own). The gate runs on the repository's
  self-hosted amd64 runner — the suite, text `sparkrun recipe validate`, `bash -n`, `py_compile` —
  because nothing in CI boots an engine, and the host is isolated, so `pull_request` code is safe
  there. Every job's `runs-on` resolves through one definition, the repository variable
  `RUNNER_LABELS` (a JSON array, default `self-hosted`): a host change is one variable edit, never
  a workflow edit, and `tests/test_ci_workflows.py` fails a job that keeps a literal hosted label
  unless it is in `HOSTED_EXCEPTIONS`. That list has one entry: the arm64 image build, because the
  runner is amd64 and has no QEMU.
  The self-hosted host refuses passwordless sudo, so `apt` runs only on GitHub-hosted images and
  the host must carry its own toolchain; it also has no `gh`, so the gate installs a pinned `gh`
  release into `~/.local/bin` there (the autofactory tests shell out to it). Two checks degrade visibly rather than silently:
  `uv sync` (tolerated; if it fails, the stdlib suite plus `py_compile` run on the runner's own
  `python3`) and
  `sparkrun recipe validate`, which skips with `SKIPPED: sparkrun not installable in CI` only when
  the binary is genuinely absent. The gate installs the build `recipes/MECHANICS.md` re-derived its
  cites against — `git+https://github.com/spark-arena/sparkrun@d4f8e82`, printing
  `sparkrun --version` — because an unpinned tool install drifted and failed the cite guard on a
  correct tree. A binary that exists but does not run — half a `uv tool install`,
  measured in run 42580641156 — reddens the step with its own message, because presence is not an
  install and a silent skip there would read as a validated tree. The three arm64 image jobs
  (`llamacpp-engine.yml` `build-upstream`/`build-kolibri1`/`build-decision2`, one Dockerfile each
  — stock upstream plus the kolibri1 and decision2 forks — pushed as `upstream-<short>-<YYYYMMDD>`,
  `kolibri1-0.4.0-68fa28b-cu135` and `decision2-3c64a58-cu135` tags inside the one
  `ghcr.io/littlecedar/littlecedar-llamacpp` package, on the run's own `GITHUB_TOKEN` with
  `packages: write`, so no registry secret is stored on the repository) stay on GitHub's hosted arm64 runner,
  `ubuntu-24.04-arm` — the one documented exception — and run on a push to an `autofactory/**`
  branch and on `workflow_dispatch`.
  **A leg is not a per-PR cost.** Before any arm64 runner starts, a `changes` job on
  the same runner diffs the pushed range (`github.event.before`; a new branch has no base, so it
  builds all three) and sets one boolean per leg from inputs declared in that job: the leg's
  Dockerfile (`recipes/explore/Dockerfile.llamacpp-upstream`,
  `recipes/explore/Dockerfile.kolibri1-llamacpp`,
  `recipes/decision/Dockerfile.llama-cpp-decision2`), a changed recipe whose text pins that leg's
  image tag, or a shared path (either workflow, `.github/scripts/llamacpp-changes.py`), which
  rebuilds all three; a dispatch builds all three. The `build-*` jobs stay in the check set and
  report `skipped` when a diff touches none of their inputs, so an unrelated PR costs ~1 minute of
  `changes` instead of 3 × 14–21 arm64 runner-minutes. The host is enough because no GPU is needed at
  build time: `nvcc` comes from `nvidia/cuda:13.5.0-devel-ubuntu24.04` and the arch gate is
  `cuobjdump` on the linked binary (it links `libcuda.so.1` but never loads it). The disk preflight
  stays: one step prunes toolchains a Docker build cannot use and fails with an `::error::` under
  20 GB free rather than letting the link die on ENOSPC. There is still no
  pytest/ruff/black/mypy configuration anywhere (`.ruff_cache/` on disk is leftover) and no
  pre-commit: linting is syntax checks only — `bash -n`, `py_compile`, `sparkrun recipe validate`.
- **CI never fails a run for finding drift — the report is the signal.** Drift is this registry's
  normal state, so `refresh-sweep.yml` always exits 0: the counts and the drift table go to the run
  summary, the report is uploaded as an artifact, and one open issue labelled `pin-drift` is
  updated in place (exit 2, "could not run", also adds `sweep-broken` so it stands out in the issue
  list). `exit_code_on_drift: true` on a manual dispatch is the only way to make drift fail a run,
  and its default is `false`. `llamacpp-engine.yml`'s report job is likewise report-only: API
  errors print as `ERROR:` lines and never turn the run red. Neither workflow edits recipes — even
  the sweep's manual `apply: true` mode only rewrites the runner's throwaway tree, prints the
  per-arm boot checklist and stops (no commit, no push). A pin change is still boot-gated by lane
  policy, on hardware a hosted runner does not have. **Issues are enabled** — owner decision
  2026-10-22 (`mad-science/QUESTIONS.md` `#10`), applied as
  `gh api -X PATCH repos/littlecedar/sparkrun-recipe-registry -f has_issues=true` returning
  `has_issues: true` — so the sweep's `hasIssuesEnabled` check passes and it maintains its single
  `pin-drift` issue **in place**, one row that is updated rather than re-created. If the tracker is
  ever turned off again, the sweep still degrades cleanly: it prints
  `SKIPPED: repository issues are disabled` and leaves the run summary as the signal.
  **A deliberate hold is declared, never silenced**: `tools/refresh-sweep-accepted.json` lists
  the pinnings that are correct as frozen
  (each with a `reason` and a `since`), an accepted row is still printed and does not count as
  gating drift, and an entry that matches no row is `stale-acceptance` and does gate — so a hold
  that was fixed cannot linger.
  **Where the daily drift signal lands, in order** — a green run is not a subscription, so read
  these and not the run's colour: (1) the run summary's **first line is a stable marker**,
  `pin-drift: <n> gating rows (<m> accepted, <k> report-only) | exit <code> | <recipe/pin/build-input counts> | generated
  <ts>`, written by `.github/scripts/sweep-marker.py`; find the run with
  `gh run list --workflow refresh-sweep.yml --limit 1` and grep `^pin-drift:` in its log or page.
  (2) the artifact **`refresh-sweep`** is the retained copy — `sweep.md` + `sweep.json`, retention
  **90 days** — fetched with `gh run download <run-id> --name refresh-sweep`; that file, not a
  re-run, is where a session should read the full drift table. (3) the single `pin-drift` issue,
  **live since 2026-10-22** and created or updated in place on every non-apply run (exit 0 gets
  the clean report and title `Pin refresh sweep clean`); if the tracker is ever disabled the sweep
  prints `SKIPPED: repository issues are disabled` and this leg greys out, leaving (1) and (2).
  `exit_code_on_drift: true` re-arms a red run if a human ever wants the page.
- **CI never bumps a model pin, and `--apply` is container-only.** The sweep's `--apply` rewrites
  only `container:` lines whose tag resolves to a newer digest, refuses a non-empty
  `git status --porcelain`, and never touches a `model_revision:`; a model re-pin stays a boot-gated
  lane decision (see `tools/README.md` §refresh-sweep.py). Do not expect CI to move a pin, and do
  not treat its drift report as a request to.
  **A re-pin is boot-tested as soon as a free slot of the right size exists** (owner rule 2026-11-22,
  ViBoard thread t24), and the pin moves in that boot's commit — no carrier-lane ride-along. An
  affected arm is one machine-runnable autofactory item (`repin-<arm>`, recipe + `tp`, ~0.5 h
  provisional); the boot is the test, so a docs-only delta still gets a healthy serve and one cell,
  and the eight arms retired to `attic/` need no re-pin. **Operational precondition:** the
  free-slot scheduler is autofactoryd (`autofactory.service` on the workstation), which ranks its
  own queued production items and refuses a node that has a running container, a live window lock, a
  lease or a fence. **It restores its last intentional scheduler state on startup** (verified
  2026-12-08 against `runtime._apply_startup_pause_policy`): after a restart it auto-resumes when the
  last state was running and recovery opened no exception/triage gate, and stays paused only when the
  last state was paused, on a first run, when recovery opened such a gate, or when the pipeline is not
  ready. `autofactory status` reports which.
- `tests/` and `tools/` must stay **stdlib-only** (parse recipes as text; no PyYAML). Never add a
  dependency there. `plugins/` is the one tree that imports `sparkrun`, by definition: a module
  there is loaded *inside* a sparkrun process, so it is not runnable standalone and not a tool.
- Mods are bash + stdlib Python; in-container installs use
  `pip install --force --break-system-packages` or `uv pip install` with `UV_LINK_MODE=copy`.

## Testing & QA

- **CI runs the gate in path-scoped, duration-balanced bundles.** `.github/workflows/gate.yml`
  diffs a PR's merge commit against its base, a merge-queue combined commit against
  `merge_group.base_sha`, and a branch push against `github.event.before`, turning the
  changed paths into five booleans (repo, autofactory, validate, syntax, docs); a bundle
  whose paths did not change runs nothing. Pure prose (`.md` docs under `autofactory/`,
  `mods/`, `tools/`, `benchmarking/`, `tuning/`, `plugins/`, `.githooks/`) selects no code
  suite; the consumed docs select the small non-matrix `docs` job, which runs the tests
  that read tracked docs (`README.md`, `AGENTS.md`, the PR template, recipe/lane/mod docs,
  `recipes/MECHANICS.md`, and the cache-audit policy docs). Runtime prompt templates under
  `autofactory/autofactory/prompts/` remain autofactory inputs.
  The three repo-wide guards — `test_doc_hygiene`, `test_tracked_address_hygiene`,
  `test_no_sync_conflict_copies` — always run, because their facts are counts over the whole
  tracked tree and no path list can scope them. The repo suite (16 shards), the autofactory
  suite (8) and the recipe validates (6) are split by `tools/ci-shards.py` over measured
  per-unit durations in `tools/ci-shard-times.tsv`; slow autofactory modules are split by
  class, then a still-slow class by individual test method, so LPT can balance the 8 shards
  without adding runner allocations (`method_split_above`). Classes with shared mutable
  class/fixture state are listed in `method_split_exclude` and stay whole as their class
  unit; `WebdjangoBoardTests` is excluded because its `setUpClass` Django database/board
  state is order-coupled across methods (real CI shards 1 and 3 failed when it was split).
  Method rows are timed inside one class process, so process/import/setUpClass cost stays in
  the class row; the Django checks on
  shard 2 enter the pack as a fixed 12 s `shard_overhead_ms` cost. The roster is the tracked tree,
  so a new test module still runs (median weight, printed warning) and
  `tests/test_ci_shards.py` fails when the table is missing it, a split class's method list
  drifts, or an excluded class has method rows. Re-measure with
  `python3 tools/ci-shards.py measure --suite repo` (or `autofactory`), or
  `measure --suite repo --only tests.test_x` for the one module a
  rebase just brought in; add `--split-methods-above 1` when forcing a class split. The repo
  job installs the sparkrun tool only in the shards whose
  units read it (`test_mechanics_cites`, the recipe-validation class in
  `test_qwen3_vl_embeddings`); `SPARKRUN_REQUIRED` is set there so a missing install fails
  instead of skipping green, and `tests/test_ci_shards.py` fails when a module that reads the
  binary is not named in that predicate. The only required check
  is the `gate` job, an `if: always()` aggregator that fails when a selected bundle did not
  pass and prints why every other bundle did not run — a skipped job never reads as green.
  A base we cannot fetch (a tag push, `workflow_dispatch`, or a rewritten/gone base) selects
  every bundle: slow is safe, a gap is not.
- Framework: stdlib `unittest`. `uv run python -B -m unittest discover -s tests -v` runs it; the
  suite total is derived by discovery (`unittest.defaultTestLoader.discover("tests").countTestCases()`)
  and stated nowhere, so a new test never edits a document. 6 skipped in CI and 5 in this clone on
  2026-12-10 (a skip count needs the run, so it carries its date).
  CI's six, by id and cause: `test_ifm_recipes.FilesExist` (the git-ignored K2-09B docs are
  absent on a fresh checkout), `test_pooling_bench_framework.PluginSurfaceTest` (`sparkrun` is
  not importable in the repo venv), `test_ci_shards.Packing` (the autofactory venv is absent
  in a repo shard, so its class list cannot be read), and the node-gated autofactory classes
  in `test_live_view`, `test_dagr_board` and `test_graph_visualization`. The
  `sparkrun`-dependent cases now run in CI instead of skipping:
  `test_mechanics_cites.MechanicsCites` and
  `test_qwen3_vl_embeddings.TestSparkrunValidation` sit in shards that install the tool.
  This clone reports five, the same `test_ifm_recipes` doc case and
  `test_pooling_bench_framework` case plus three host causes: the four `test_mechanics_cites`
  cases and `test_qwen3_vl_embeddings.TestSparkrunValidation` run here because `sparkrun` is
  on PATH; `test_bash_ism_lint.NegativeControls.test_an_execution_check_runs_only_where_dash_exists`
  skips (no `dash` here; CI has it) and so do the two `test_ds4_recipes` picom mount-gate
  cases, `PicomLaneContract.test_a_disabled_runtime_cache_refuses_the_overlay` and
  `PicomLaneNegativeControls.test_control_mount_gate_inverted` (`/` is not writable here,
  while a CI runner's `/tmp` sits on it). The total is no longer a
  remembered snapshot: `tests/test_doc_hygiene.py::SuiteTotal` compares every stated total against the
  discovered test count and fails naming the stale line, so a session that adds or removes tests takes
  the number from that failure's message and both statements in this file move together. Only the
  **skip count is a snapshot**, and it keeps the date of the run that produced it.
  The K2 MoVA-36B lane's 64-test guard lives in
  `attic/ifm/` and is no longer auto-discovered; it runs there as
  `uv run python -B -m unittest attic.ifm.test_ifm_36b_recipes`. Single module: `uv run python -B -m unittest tests.test_ds4_recipes`;
  single case: `uv run python -B -m unittest tests.test_ds4_recipes.RecipeStructure.test_recipes_exist`.
  **A `#!/bin/sh` stub a test writes must be POSIX** — this workstation's `/bin/sh` is bash
  and CI's is dash, so `${@: -1}`, `[[ ]]`, `==` in `[ ]`, `local` and `function f {` pass
  here and fail there (2026-11-08: seven consecutive red runs from one such stub), which is
  why `tools/bash-ism-lint.py` fails the push-gate on them and a stub that needs bash says
  `#!/usr/bin/env bash`.
  The suite needs no HOME override (its one `sparkrun` call sets HOME itself and skips when sparkrun
  is absent); an offline variant exists: `uv run --offline python -B -m unittest discover -s tests`.
  **`test_doc_hygiene` reads the worktree's `AGENTS.md`, so on this shared clone a peer's
  uncommitted count edit makes the guard pass against bytes you are not committing** — before pushing
  a test-adding commit, compare the two numbers your commit will actually carry:
  `unittest.defaultTestLoader.discover("tests").countTestCases()` against the suite total in
  `git show HEAD:AGENTS.md`, and move both statements in the same commit — on the committed tree that
  is one command, `uv run python -B tools/doc-census.py --fix`; otherwise the gate goes red one
  commit later (measured 2026-11-06: seven new tests landed under a stated 1252).
- **`COOP.md` ledgers are working files, not registry content.** The two that had been committed
  (`attic/qwen4/COOP.md`, `recipes/ifm/COOP.md`, the latter a 2026-10-07 reconstruction) were
  **removed from git on 2026-10-10** and `**/COOP.md` is now git-ignored, so a fresh clone cannot
  re-introduce one. Their durable content lives in the lanes' `README.md` and `attic/<lane>/AGENTS.md`/
  `NOTES.md` (and the recipe comments); the guard that required the ifm copy was dropped with it.
  Untracked lane copies on a working tree, like `recipes/qwen3/COOP.md`, are a live writer's scratch.
- `tests/*.sync-conflict-*.py` (22 tests) is **skipped** because discover rejects dashed module
  names before it can report them, and it is tracked in git — do not delete it.
- **A conflict copy is a launchable artifact, not litter.** `.gitignore:18`
  (`**/*.sync-conflict-*`) keeps such a file out of git while it still lands on disk, and sparkrun
  reads the working tree: a copy under `recipes/` is a runnable recipe, one under a lane's `mods/`
  changes what a recipe ships, and one under `.github/workflows/` becomes another workflow (a second
  nightly sweep, measured 2026-10-22). `tests/test_no_sync_conflict_copies.py` walks `recipes/`,
  `mods/`, `tools/`, `tests/`, `benchmarking/`, `plugins/`, `tuning/`, `.sparkrun/` and `.github/`,
  matches root-level files by name (three `AGENTS.md` copies sat there on 2026-11-08),
  and allows exactly one path — the tracked `test_qwen3_vl_embeddings` fixture just above. Delete a
  copy the moment it appears; never `git add` it, and never leave it where a launch can see it.
- Guards are over shipped artifacts, not units: recipes parsed as text with a hand-rolled YAML
  subset parser, mod `run.sh` sliced/executed in temp dirs (the `<<'TPL'` heredoc is executed by
  `tests/test_qwen3_vl_embeddings.py`), tools imported by path. Design rules: **every guard needs a
  proven negative control** (166 control tests in 24 `NegativeControls` classes, re-measured
  2026-10-22); an empty or missing parse must raise, never return `[]` or pass vacuously; text scans
  strip whole-line comments and anchor with `(?m)^`; a negative-control anchor must be a stable key
  name, never a tunable value (`gpu_memory_utilization: 0.80` broke at the next retune); and a guard
  suite silently covers only the files in its roster constant — when a suite grows a lane, add the
  lane's files to every roster constant and expect new failures (that is the point: three ds4
  spelling guards passed vacuously on a new vLLM recipe until its file was added).
- Dash-named tools (`tools/pooling-bench.py`, `tools/needle-haystack.py`) are imported via
  `importlib.util.spec_from_file_location` with the module registered in `sys.modules` **before**
  `exec_module`, or `@dataclass` fails.
- Mod-local harnesses are standalone scripts, not unittest; exit 2 means the harness could not run
  and is never a verdict on the patch:
  - `uv run python attic/qwen3/mods/fix-sglang-spec-metrics-empty-verify/test_spec_metrics_guard.py <tokenizer_manager.py>`
    (0 = patched, 1 = unpatched/crashes).
  - `uv run python attic/ifm/mods/patch-sglang-k2-horizon-fp8/test_k2_fp8_guard.py <srt/models/xllm.py>`
    (0 = fully patched, 1 = stock or gate-only).
- No coverage tooling and no coverage expectation; a guard is judged by its negative control, not by
  lines executed. Tests that pin wording, copies, or incidental defaults are deleted, not updated.
