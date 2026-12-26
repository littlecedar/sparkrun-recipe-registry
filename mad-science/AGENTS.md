# AGENTS.md

Agent guidance for working in `mad-science/` and quoting from it; the human-facing locator and index is
[`README.md`](README.md) beside this file. Evidence vocabulary is shared with the directory: **VERIFIED** =
read from a primary artifact or measured here; **LIKELY** = strong secondary evidence; **SPECULATIVE** =
reasoning without a source. Nothing here is authoritative over the shipped `recipes/`, `mods/`, or
`benchmarking/` docs — where they disagree, the shipped doc wins.

## Contents

- [Register protocol](#register-protocol)
- [Long-form evidence — the rule behind the one-line rules](#long-form-evidence--the-rule-behind-the-one-line-rules)
  - [Measurement discipline before shipping a default change](#measurement-discipline-before-shipping-a-default-change)
  - [Guard, test, and harness conventions](#guard-test-and-harness-conventions)
  - [Stale claims — read critically](#stale-claims--read-critically)
  - [Keeping this digest accurate](#keeping-this-digest-accurate)
- [Known-stale flags — verify before quoting](#known-stale-flags--verify-before-quoting)

## Register protocol

**Register protocol, one line:** every work item is an item in the live factory — now
**autofactory-temporal** (`/home/siv/src/autofactory-temporal`; the legacy autofactory board was
`http://127.0.0.1:8420/board/`). The queue-era record moved to
`autofactory-temporal/docs/legacy/mad-science-queue/` on 2026-12-25, with the still-current rules in
`autofactory-temporal/docs/legacy/REGISTER-PROTOCOL.md`: a discovery candidate is a `discovery`
intake, an idea is `support/backlog`, an owner question is a `support` item at `awaiting_approval`,
and a production arm walks `fit_assessment → pre_production → performance_assessment →
inclusion_assessment → asset_acquisition → done | retired`. An item is not bootable before its
authoring gates clear; the factory's own state machine refuses the rest. Session narrative goes to
[`SESSION-RECORD.md`](SESSION-RECORD.md), and a closed item to [`../attic/DONE.md`](../attic/DONE.md)
verbatim — never leave a question buried in a lane README, a board cell or a commit body.
`queue.json`, `queue.schema.json`, `QUEUE.md`, `REGISTER-DESIGN.md`, `STATUS.md` and
`import-legacy-20261206.json` are **frozen provenance** since 2026-12-06 (archived in temporal); the
register tooling is deleted and nothing writes them.

## Long-form evidence — the rule behind the one-line rules

The mechanical digest that used to live here (recipe grammar, CLI and launch mechanics, mod
authoring, env/portability/distribution, SGLang and vLLM engine flag semantics, checkpoint and
model-path mechanics) was merged into shipped documentation on 2026-12-25:
[`../recipes/MECHANICS.md`](../recipes/MECHANICS.md) (including §Speculative drafters — families and
the weights gate) and [`../mods/README.md`](../mods/README.md) (§Authoring mechanics and failure
modes). Where a shipped doc states a rule, it wins; what remains below is the general program
evidence behind [`../AGENTS.md`](../AGENTS.md) — measurement discipline, guard conventions, stale
claims and known-stale flags. Evidence vocabulary matches the directory (**VERIFIED** / **LIKELY** /
**SPECULATIVE**).

### Measurement discipline before shipping a default change

[`../benchmarking/README.md`](../benchmarking/README.md) and [`../attic/qwen3/DEPTH-COST.md`](../attic/qwen3/DEPTH-COST.md) carry this doctrine in shipped form; every item below was learned by publishing a wrong number.

- One boot cannot rank arms: the GB10 inter-boot scatter is 7–25% (3–25% across cells), a `+12.6%` that looked real at `runs=3` collapsed at `runs=7`. Use ≥3 boots, a same-config control boot in the same window, and medians.
- A noise floor belongs to a (configuration, cell) pair, never to "the boot", and it must not be inferred from a comparison you already decided is null.
- A bench cell emits TWO records and both carry `tg_throughput` (a context-prefill record and a decode record). Grouping by concurrency alone doubles the cell count and fakes bimodal boots; skip `is_context_prefill_phase`. Print the record count per cell before interpreting any table.
- `pp_req_throughput` is prompt-size ÷ TTFT, not a prefill speed (verified numerically: `pp_req_throughput × e2e_ttft == prompt_size`). The aggregate `pp_/tg_throughput` columns are windows opening at submission, so they charge scheduler queueing to a phase; use per-request columns for any "this phase got slower" claim.
- Prometheus gauge dicts are keyed by label set, not metric name, so the obvious nested lookup returns `None` for every row; assert a nonzero before believing a zero. `spec_accept_length` is last-written, not a window mean; `cache_hit_rate` is 0 during pure decode.
- Provenance of an arm is several separate facts: a run's recipe comes from *that run's* `recipe_qualified_name` (the `measurement_recipe_state` field is often `None`); a `declared_hash` is a registry-declaration hash, **not** the executed configuration; and a cross-recipe throughput comparison is not a knob comparison. Derive any output-file → bench-id mapping by hashing (`sha256(output.json) == sha256(bench_<id>/consolidated.json)`), not by recollection.
- Pass `--fresh` for any intended new measurement (a complete bench id is re-emitted with no requests and exits 0 — grep the log for `re-emitting`), and give every citable run an explicit `--output` name (the derived filename is overwritten by the next run of the same recipe+profile). `runs/` is scratch and gets reaped; the `--output` file is the durable artifact and carries the same records.
- An `-o` override that changes nothing reads as a null result — read the launched serve command and the *resolved* value of the default it is meant to beat before calling an arm neutral.
- Do not benchmark on a node that still has your probe containers. And the prompt set is part of the measurement: synthetic/repetitive prompts measured +25% higher speculative acceptance than natural ones.
- C1 is completion-length sensitive — a varied short-answer prompt dilutes the decode rate. Quote the steady-state C4/C8/C16 columns, and read the granted KV pool from the boot log, never from a computed estimate.
- A deep prefill looks like a wedge: a ~799K-token prompt at ~600 t/s takes 20–23 minutes, `/health` returns 200 while generation times out, and killing the client does not cancel the in-flight prefill. Distinguish busy from wedged by worker CPU ticks (`/proc/<pid>/stat`), serve-log progress, and load average — not by a second request.
- A fix recorded only in prose has no guard: a launch-killing `block_size` constraint had a recipe comment and a findings entry and no test. When you extend a test loop to a new input, inject a defect and watch the suite go red.
- The completion gate is "is there a boot/run behind it?", not "does the reasoning hold?" — a device-free probe is necessary but not sufficient; a fix is not done until the motivating gate is observed closing on real hardware.
- Quality-battery artifacts: thinking-ON makes reasoning models emit empty `content` on hard items (a max-token artifact), so run thinking-OFF; and greedy text equality is not a prefill-correctness gate (cold long prompts diverge run to run under bounded replay).

### Guard, test, and harness conventions

- The suite is plain `unittest`, not pytest, and `tests/`/`tools/` are stdlib-only on purpose (they must run on a head node, in a container, or on a laptop with no venv). Dash-named tools are imported with `importlib.util.spec_from_file_location` and **registered in `sys.modules` before `exec_module`**, or `@dataclass` fails.
- Guard suites silently cover only the files in a roster constant: the ds4 suite had `ALL = [4 sglang recipes]`, so three spelling guards passed vacuously on a new vLLM recipe and adding the file surfaced all three at once. When a suite grows a lane, add the lane's files to every roster constant and expect new failures — that is the point.
- Every guard needs a proven negative control; a guard that has never failed a deliberately-broken input is untested. Mutation-verification found one guard vacuous (placeholder never substituted) and one firing on the recipe's own comment — guards read the *rendered* artifact, with whole-line comments stripped first. A negative-control anchor must be a stable key name, never a tunable value (`gpu_memory_utilization: 0.80` broke at the next retune).
- Mod-local harnesses exit 2 for "harness could not run", so exit 2 is never a verdict on the patch.
- No Makefile, linter, or CI: the repo gate is `unittest discover` + `sparkrun recipe validate` (plain, not `--strict`) + `bash -n` on mods + `py_compile`, then remove `__pycache__`.

### Stale claims — read critically

A remembered fact is the most dangerous kind: each item was true at some point and is now superseded, or conflicts with a shipped doc. Trust the shipped doc.

- "The HF cache is a shared NFS mount" is stale. Each runner node now has its own node-local cache and sparkrun distributes every model to each node (cutover dated 2026-10-03). Any doc or comment still saying "shared HF cache" / "NFS cache" is wrong.
- A flat "cap `gpu_memory_utilization` at 0.85" is superseded by a per-lane, per-engine rule: the fraction is relative to free memory at that engine's boot, and on GB10 the value is a unified-memory hazard.
- The K2-Horizon MoVA-36B sub-lane is withdrawn: it lives under `attic/ifm/` and is no longer auto-discovered, so any "ship it" framing is stale.
- A mod's `MOD_TIMEOUT` does not bound the hook — the runtime enforces a hard 600 s pre-exec timeout on top, which `MOD_TIMEOUT` cannot extend. *(SUPERSEDED 2026-10-29: on 0.4.3 the hook deadline is `hooks.timeout_s`, default 3600, overridable per entry; `timeout: 0` is unbounded. See the 600 s bullet above.)*
- `distribution_config.models.enabled: true` (remembered) and "omit the `distribution_config:` block" ([`../attic/ds4/AGENTS.md`](../attic/ds4/AGENTS.md) §5) name opposite actions but are behaviorally equivalent when relying on sparkrun's default. Prefer the shipped doc's "omit the block".
- `runs/*.json` vs the `--output` file: [`../benchmarking/README.md`](../benchmarking/README.md) says to read `runs/*.json`, while measurement practice says `runs/` is scratch and reaped and the durable citation is the `--output` file (same records). Hold both: read `runs/` while it exists, cite the `--output` file for anything you may need later.
- `recipe validate` as the gate does not prove a recipe launches — it does not resolve mods. A green gate plus a clean dry-run is still not a boot.
- Recipe counts drift: the ds4 set changed repeatedly (EXL3 removal, TP=6 additions, SGLang removals, then new Knapcio/TensorFold lanes). Re-list `recipes/*/*.yaml` before trusting a count.
- A remembered v2 schema note listing top-level keys `name`, `defaults`, `environment`, `command`, `mods` is stale: the shipped grammar bans `name:` and the env block is top-level `env:`. The surrounding placeholder/defaults rules are correct; that one line is not.

### Keeping this digest accurate

- Nothing here is re-derivable from a throwaway tree, so if a fact changes, change it **here**.
- Before publishing a number from the engine-semantics or measurement sections, re-read the artifact that contains it in the same turn. Absence of a result is a result and gets written down as one.
- When a lane ships a new rule, add it to the lane `AGENTS.md` first; this digest is long-form evidence and the cross-engine reference, not the place for a new invariant.
- Keep hostnames and internal addresses out of this file — it is tracked and the registry is distributed to third parties.

## Known-stale flags — verify before quoting

- **`../attic/ds4/AGENTS.md` §5, "No `distribution_config:` block" — superseded in its stated basis.**
  The recipe-level advice (reintroducing `enabled: false` would strand workers) still holds, but the
  reason it gives — that sparkrun's default distributes both model and container — no longer describes
  the fleet: on 2026-10-24 the WOPR cluster profile sets `distribution.model` = `enabled: false`,
  `skip_fan_out: true`, `preserve_perms: false` (see [`../AGENTS.md`](../AGENTS.md) and
  [`BEEGFS-REPORT.md`](BEEGFS-REPORT.md); backup `WOPR.yaml.bak-pre-shared-cache-20261024`). Read §5
  as "do not pin distribution in the recipe", never as "the default will fan out"; distribution now
  comes from the profile. The same correction applies to the "HF cache is per-node" bullet in
  `MECHANICS.md` §Env, portability, and distribution.
- **SHA citations in `attic/` resolve only at post-rewrite SHAs.** Git history was rewritten
  2026-10-22 (`aac85ec` → `240ecd6`, 849 commits, **every SHA changed**; 298 in-tree citations were
  re-pointed through filter-repo's commit-map). A pre-rewrite SHA quoted in an older copy of any attic
  doc resolves nowhere in this repository — the old objects live only in `/tmp/purge-backup/`
  (`pre-purge-20261022-141525.git`, `pre-purge-mirror.git`).
- **`../attic/PRIMARY-README-ARCHIVE.md` declares its own link breakage**: the quoted blocks were
  written for the root `README.md`, so their relative links (e.g. `qwen4/README.md`) do not resolve
  from the archive's location — resolve them from `recipes/`. Do not "fix" them into resolving; the
  quoted text is verbatim by design.
- **The digest's entry calling the shared HF cache stale is itself stale.** The 2026-10-03
  "each runner node has its own node-local cache" cutover was reversed on 2026-10-24: the HF cache
  lives entirely on the BeeGFS pool, all six nodes symlink `~/.cache/huggingface` to it, and the
  residency check is `du -sbL` through the snapshot plus the fetch's exit code (see
  [`BEEGFS-REPORT.md`](BEEGFS-REPORT.md)).
