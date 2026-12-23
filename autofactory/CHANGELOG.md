# Changelog

All notable changes to autofactory are recorded here. The format follows
Keep a Changelog, and the project follows Semantic Versioning with the pre-1.0
rule: while the version is 0.y.z, MINOR releases may break the public contracts
named in `AGENTS.md`; PATCH releases do not.

## [Unreleased]

### Added

- Discovery and asset admission now carry capability identity, not just model names: `recipe_index`
  extracts weightless/steering/GLP vector/plugin capability (model family, checkpoint, vector
  repo/revision, runtime) from live recipes and the attic; `discovery_screen` compares every
  candidate's full `source_urls` set and capability against live arms, archived arms, active items
  and refusals, refuses feature cards without structured identity (`identity_required`), refuses
  duplicate capabilities (`duplicate_capability`) when `why_not_duplicate` claims a new vector or
  checkpoint the facts do not prove, rejects archived capability matches, and routes a new runtime
  route for an already-served model+vector capability to an owner gate (`owner_gate_required`)
  instead of auto-creating an asset. Build asset cards are content-addressed across consumers
  (`build:<sha256(BuildSpec + Dockerfile content)>` with `spec.asset.requirement_key` unique among
  live cards, schema 40; legacy consumer-prefixed keys stay reusable by digest), validate
  `recipe_path` existence (or `new_recipe`) and checkpoint/vector/runtime consistency at admission,
  and link support cards to an existing requirement card instead of duplicating it.
- Performance Assessment now detects engine-core stalls and benchmark silence
  instead of passing them through as measured: vLLM's `EngineLoopWatchdog`
  warnings (`Engine core has spent ... blocked, not idle`) and llama-benchy
  progress gaps over 300 s are scanned from each leg's harvested logs and
  refused with `engine_stall` / `progress_stall` receipt and stage-run
  classifications, a `stall-diagnostics.json` snapshot (warnings, blocked
  seconds, leaf frames, timestamps, log paths), and an `engine_stall` watch
  warning finding. The boot log channel now tails `/tmp/sparkrun_serve.log`
  inside the rank container (resolved by staged-recipe label) and matches
  sparkrun's `sparkrun_<task>` solo workload id, so the heartbeat's container,
  serve, and io evidence reflects the live engine; a healthy slow boot/load
  without stall diagnostics still measures.
- Selecting arms or a lane on the Lanes and Arms page now queues one durable
  support card per retirement batch (`retirement-sweep`, plus the select/hold
  APIs): the card authors the attic move, manifest, lane docs, tests and census,
  and the batch's selected rows clear only after the target recipes leave
  `recipes/`. Stale hold rows are recorded as no-ops, and support authoring
  accepts declared deletions of tracked files so a move can commit; a lane
  selection expands through `tools/retire-select.py`.
- The supervisor's periodic orphan-run sweep no longer interrupts a watch
  decision turn while its card stays queued; the turn's own decision bound
  closes it, and the startup sweep still closes one left by a daemon restart.
- `fence-keepalive` and `gap-sweep` run on their own scheduled guard worker, so
  a 900 s watch decision turn can no longer hold the shared worker, blind the
  60 s fence health probe, or delay a booked gap window.
- Self-repair on a production card whose technical gate already waits on its
  support child is a no-op: a repeating watch finding no longer rewrites the
  item spec and bumps its version on every five-minute pass.
- Fatal-line matching no longer treats SGLang's one-line `server_args=ServerArgs(...)`
  config echo as an `EngineStart` failure: the NCCL/CUDA pattern stays within
  200 characters of the fatal word, and config echoes are explicitly skipped.
  This false positive killed a healthy 4-boot perf run mid-sequence on
  2026-12-21.
- Check D resolves a flare-glp arm's served weight repo (`flare_glp.source.repository`)
  instead of its top-level runtime-cache leaf `model:`, so community quantisations of the
  base model no longer flood the support backlog, and the D finding reason names the
  observed child repo so sibling-quant cards stay distinguishable.
- The resolver sweep skips a retired `not_fixable` case instead of re-recording
  `resolver.no_fix` and bumping the case row on every supervisor tick; only the first
  sweep retires affected work and records the verdict. An `applied` case saves only
  when its merge job turns `merged` or `blocked`, not on every tick while the job
  waits in the queue.
- Resolver and reviewer turns get a staged read-only database tool at
  `.resolver/bin/resolver-db` instead of hand-rolling `sqlite3`: `tables`,
  `describe`, `item`, `gate`, `events`, `runs`, `case` and a bounded
  SELECT/EXPLAIN `query` subcommand return compact JSON from
  `.resolver/db-snapshot.db`. The tool opens only that snapshot immutable
  read-only (`mode=ro&immutable=1`, `PRAGMA query_only=ON`), validates one
  statement, denies writes/ATTACH/PRAGMA/unsafe functions in a SQLite
  authorizer, caps rows, cells, VM steps and output bytes, and refuses any path
  other than a `.resolver/db-snapshot.db` regular file, so the live factory
  database cannot be opened or mutated. Both stage prompts point to the tool.
- Asset acquisition is now one dependency-linked DAG card per asset: schema 37 adds
  `ItemKind.ASSET`, production `Stage.ASSET_ACQUISITION`, the live-key partial unique index and
  `db.ensure_asset_acquisition`. Downloads key on `download:<repo>@<revision>` (shared consumers),
  builds/pulls on `build:<consumer id>:<sha256(BuildSpec)>`; consumers link `asset -> consumer`,
  requeue queued at their current stage and resume after `done`. Deterministic `pipeline/asset.py`
  probes the head snapshot, opens the owner `asset_acquisition` gate on the asset card, admits
  bytes and downloads on head or builds through `ContainerImageBuilder` from the consumer checkout,
  verifies the post-probe/digest, retries with backoff, opens `license_unlock` on auth failure and a
  technical `failure_triage` gate on exhaustion. Owner rejection retires the card and gives every
  live consumer one deduped pending owner `failure_triage` gate with the root-cause text, without
  recreating the card. Production preprod/perf hooks, support authoring `requires` (with download
  `model_repo`/`model_revision` fields) and the support boot pre-lease probe create cards instead of
  inline acquisition, phantom `asset_acquisitions` records or false `asset.acquired` events. Asset
  cards dispatch in the mechanical prefix, exempt from spend/track/stage caps but bounded by the
  global cap; done asset cards appear on Shipped and the daily report. A download card missing its
  checkpoint size (support cards carry no fit payload) resolves it from Hugging Face metadata before
  storage admission and persists `spec.asset.total_size_bytes`; unknown metadata leaves the size
  unset and admission still refuses `size-unknown`. API, labels, card ladder,
  board JS, prompts and docs carry the new kind/stage.
- Merge-queue truth and intelligent batching. Merge jobs arm with `--auto`, poll GitHub's
  GraphQL queue membership (fail-closed on probe errors), record entered/ejected/rearmed events,
  use an adaptive wait budget from depth × measured merge-group duration that rebases on drift,
  recover ejections by class under `scheduler.merge_batch.queue_retries` (conflict re-prepares,
  red opens a repair card, flake re-arms the same gated head without regating, exhaustion opens a
  `merge_queue_ejection` resolver case and leaves the PR open), and dequeue on retirement.
  `[scheduler.merge_batch]` defaults on: merge jobs select compatible queued jobs including
  operator Merge-button PRs (same origin only; forks refused), rebase a predicted chain, gate the
  combined tree with bounded bisect (single red culprit gets a repair card; an interaction opens a
  resolver case), push with `--force-with-lease`, wait lock-free for checks, and enqueue in order
  with `--match-head-commit`. Batch size derives from GitHub's `maximumEntriesToMerge` and free
  slots when `batch_size=0`; batch state is append-only `merge_batch.*` events plus member merge
  specs; `enabled=false` restores the legacy fill. Fill/reconcile guards skip job-owned PRs and
  report `queue_entries`/`queue_config`; the PR board/API expose queue retries, batch position and
  resolver case; exhausted queue blocks are not requeued or given repair cards by reconcile.
- The operator's Axe action retires a work card without deleting audit history or receipts:
  `POST /api/items/<id>/kill` requires a reason, records `item.axe`, and routes only a
  discovery-sourced holding card through the shared decline path (`discovery_refusals`
  with `operator_declined` keyed by the candidate identity, `discovery.operator_declined`,
  and `item.intake_retired`); other cards, including troubleshooting and non-discovery
  holding cards, reuse the existing retire/disarm semantics. Any recorded sparkrun boot
  tied to the card is stopped through `stop_run_boot` and its lease released only when
  clean, otherwise the lease stays for orphan-lease repair and the response warns; a
  manual item-linked lease is left held with a clear warning. Work DAG cards, item
  detail, discovery hold cards, and fleet leases carry Axe forms, and
  `POST /api/leases/<id>/kill` stops a recorded boot before release (`stop_boot` when
  unclean) or falls back to the existing release path for manual leases while refusing
  fences.
- The daily `recipe-updates` census consumes the nightly `refresh-sweep` pin-drift issue
  (staged as `pin-drift-issue.md`) for checks A–C and G's upstream signals instead of
  re-running every registry probe; a missing, malformed or exit-2 issue fails the task
  with `pin_drift_issue` before any agent turn, while `--pin-drift-issue` stays optional
  for standalone use. The sweep workflow also creates or updates that single issue on a
  clean exit 0 run (title `Pin refresh sweep clean`), so the issue never keeps stale rows.
- Re-pin cards whose target is not a recipe YAML (a mod script from the census) land at
  `support/backlog` as kept work, and legacy cards route there once with `not_a_recipe`
  instead of looping on `validation_failed`; `/api/report/daily` keeps `mission` first
  over HTTP; the health banner warns only on tracked worktree edits, never untracked lane
  stubs; and paused health still reports a holding card's stored intake refusal.
- The shared clone is guarded at the write and reported when the dirt lingers: a tracked
  `.githooks/pre-commit` refuses a commit whose worktree root is the operator's shared clone
  (concurrent sessions share that tree and index, so the commit sweeps their staged work),
  does nothing in a linked worktree, and takes `ALLOW_SHARED_CLONE_COMMIT=1` as the operator's
  override. The watch pass turns the same `git status` read into `shared_clone_dirty`: one warn
  naming the count and the first three tracked paths once the dirt has outlived 10 min, the
  first sighting kept in `<state_dir>/shared-clone-dirty.json`.
- The recipe-updates ingest routes each finding to the lane that keeps it: a triggered
  pin with a resolved old -> new diff lands queued at `intake_repin`; a maintenance-source
  finding (quant, lint, route) maintains a shipped card's health and lands queued at
  `support/backlog` with `spec.updates.routed = {to_track, to_stage, reason, at, by}`; a
  pin finding with no resolved diff lands already retired with
  `spec.updates.verdict = {code: needs_agent, ...}` and its key closed for dedupe, so two
  sweeps land one card. The `intake_new` pass moves any non-discovery-source card
  (`source_not_selected`) to the support backlog as kept work, with the move on
  `spec.intake` and event `item.intake_routed`, instead of refusing it forever; a
  discovery card of a kind no holding lane consumes (`kind_not_supported`) is retired
  with the reason on `spec.intake` and event `item.intake_retired` (`queue reassess`
  reopens one). A legacy pin-less re-pin card stays queued with `needs_agent` recorded.
- The resolver pair keeps one persisted conversation instead of one fresh exchange:
  every turn appends a row to `<state>/resolver/<case>/conversation.jsonl` (resolver
  proposal, then reviewer verdict), each turn receives a newest-first projection of
  it capped by the models page's `conversation_max_bytes` setting (default 262144,
  floor 16384, schema-validated on save) plus every earlier patch under
  `.resolver/previous/`, and `_finish_iteration` records `attempt`,
  `resolver_session` and `conversation_path`. There is still no round bound: the case
  item's own allowance (`spec.budget`, written at creation from `[resolver]
  case_cost_usd`/`case_time_h`, default 10 USD/24 h) stops the pair before a turn
  whose per-turn ceiling would exceed it, as `case_budget_exhausted` with one
  `resolver.stopped` event. A resolver `recommendation: no_fix` is now a proposal the
  reviewer answers with no patch (`no_fix` retires, `disagree` continues); only that
  reviewer verdict retires the work, and `resolver.no_fix` carries `by: reviewer`.
  The daily page gains a SYSTEM NOTICES section that lists total failures only (a
  `case_budget_exhausted` stop), each linking its case, affected work, conversation
  file (`/board/items/<id>/conversation/`) and decision inbox.
- A deterministic screen refusal the reviewer may overturn (`existing_better`,
  `low_confidence`, and the reserved `supersede_required`) gets one bounded adjudication
  turn (`discovery_review.review_refusal`, stage `discovery_screen_review`, prompt
  `prompts/discovery_review.md`) that may admit the card, name one shipped arm to
  supersede, or keep the refusal; at most `[discovery] review_per_sweep` (default 3) per
  sweep, and every failure, timeout or unparseable answer keeps the original refusal with
  the raw tail in the `discovery.finished` payload. An admitted card records
  `spec.screen_review`, which `intake._screen` accepts for that exact reason so the
  admit survives promotion.
- Every published PR has one `pull_requests` record (schema 34): `record_published_pr` writes it at
  the four publish sites, the reconcile pass follows each open view's state (`open`, `conflicted`,
  `green`, sticky `merged`/`closed` with `terminal_at`), and orphan `autofactory/<id>` branches are
  adopted into a done `item-pr-<N>` card so no PR is permanently unowned; `agent/*` and `fix/*`
  branches are recorded `factory=0` and never adopted. A fresh workspace branch now starts at
  `refs/remotes/origin/<base>` and `commit_and_push` rebases before pushing, refusing a conflicting
  base with `base_sync_conflict: <paths>` instead of opening a born-conflicted PR.
- A blocked PR whose repair loop cannot progress escalates to the owner instead of looping:
  `_pr_repair_exhausted` proves C1 recurrence on the same conflict signature, C2 two failed repair
  runs, C3 the retry bound with an unchanged head, or C4 a terminal card with a frozen head, and
  the pass opens one `failure_triage` gate with `boundary=structural_change` and `details.conflict`.
  The decide route (and CLI gate verbs) gain an `option` field validated against
  `details.agent_options`: `approve` re-arms once with the note, `reject-and-close` closes with the
  conflict evidence (`closed_reason=owner_declined`), `reject-and-leave` stops retrying and records
  `owner_declined_open`. A gate on a done card decides the question without moving the card.
- `gc-sweep` reclaims terminal branches: a `merged`/`closed` record past `[gc].branch_grace_s`
  (24 h) or a factory-prefix branch with no record at all is deleted with
  `pr.branch_pruned {branch, reason}`; never `main`, a live record's branch, a branch a non-terminal
  item claims, or the gc digest branch while its digest is open. The watch gains a report-only
  `pr_drain_stalled` finding for a `factory=1` record not observed within `[watch].pr_stale_s` (6 h).

- Discovery is a three-stage track: the `discovery` scheduled task is its `scout`, and two
  tick-driven holding stages, `intake_new` (model/runtime/combo) and `intake_repin` (repin), lift
  cards across the one declared cross-track edge to production `fit_assessment`. Their live
  settings are one operator document, `<state_dir>/stage-policies.json` (`StagePolicyStore`, the
  roles-store pattern with a malformed file keeping the last good policy), edited through
  `GET`/`PUT /api/discovery/track` from the Discovery page's new **Discovery track** panel, the
  TUI's `d` screen and `autofactory track show|set`. `intake_new` ships disabled (one pass per 5
  minutes, 1 per pass, 8 per UTC day, 8 in flight, 1 h minimum age) and `intake_repin` ships
  enabled with `0 = unbounded` ceilings; the autonomy class seeds the re-pin switch once and is
  audit-only afterwards.
- The intake pass screens each candidate before admitting it: a refusal is terminal — logged in
  `discovery_refusals`, audited `discovery.screened_out`, deleted from the queue, and returned as
  `previously_refused` by the screen so the sweep never offers the identical card again. The
  track panel shows the screened-out count and the last refused keys, and a waiting card shows
  its `Intake: waiting — <reason>` line.
- The legacy `[scheduler.intake]` table is split by kind into the two policies at startup, audited
  `stage_policies.migrated`, and removed from `config.toml` (backup plus atomic line surgery),
  guarded by a one-time `<state_dir>/stage-policies.migrated.json` marker. The live scheduler no
  longer reads it.

- The item detail pane hands one item to the resolver: `e` previews the exact case id, the live
  per-turn ceiling and every refusal (a running turn, an unanswered gate, a terminal item, the
  resolver switch), then parks the item and opens the `operator:<item_id>` case in one
  transaction. The case survives the sweep, a repeat `e` folds into the open case, and the deploy
  path requeues the subject. `GET`/`POST /api/items/<id>/evict` back it; a pending gate that
  already carries `resolved_at` counts as answered and does not block the handoff.
- Re-pin proposals now require recorded evidence: `spec.repin.trigger` is one of `security`,
  `improvement`, `repair` or `operator`, and one evaluator (`repin.evaluate`) ships a security fix
  inside its verified band, a measured +5 % serve (or paired quality) improvement, or a repair at
  parity. Drift alone is report-only in the sweep and retires with `no_trigger`; a CVSS>7 security
  boot waits on the operator's plain-language authorization. `autofactory repin propose` creates a
  triggered card and `autofactory repin reconcile [--apply]` applies the policy to live cards.
- Scheduled tasks carry a fixed local hour: `scheduled_tasks.at_hour` (schema v32) plus
  `scheduled.py::next_due`, with the zone at `[scheduler] time_zone`. The three-layer schedule
  authority (seed, `config.toml [scheduler.tasks.<name>]`, `<config_dir>/schedules.toml`) is
  re-applied on every start, and the Scheduled page's per-task form plus `autofactory scheduled set`
  write the document atomically.
- Discovery has a targeted run: one textarea/prompt with URL extraction, a blank-request refusal
  before any `omp` call, and a single-flight `409 discovery_running`.
- `tools/recipe-census.json` (generated/checked by `tools/recipe-census.py`) replaces the sweep's
  80-name sample; `autofactory/autofactory/recipe_census.py` adds the live queue and unlanded arms.
  The injected census is capped at 120,000 characters: over budget it keeps the newest 40 rows per
  list, keeps per-family/quant counts for the rest, and names the omitted count in a `summarised`
  marker; the runner refuses a stage prompt over its char budget instead of sending it.
- `discovery_quality.py` scores every candidate with a deterministic, explainable rubric; suppressed
  cards and same-family candidates without evidence are refused `low_confidence`/`existing_better`,
  and the daily report groups refused candidates by reason.
- Intake admits only `model`, `runtime` and `combo` Discovery proposals; other sources and kinds
  are refused `source_not_selected`.

- A recipe fence that records a `port` derives its evidence from the endpoint instead of the task
  row: `curl -fsS --max-time 5 http://<first fence host>:<port>/v1/models` for health, and a gone
  probe that prints `endpoint answers` (so the stop path sees a holder) and exits 0 silently only
  when nothing answers. A keeper PID 1 keeps a dead serve's container `Up` and `RestartCount=0`, so
  container state is never the evidence; a record without a port derives the status pair unchanged.
- An interrupted gap open retries inside its live window instead of dying for the duration. A step
  whose ssh transport never answered (`SSHResult.no_probe`: exit 255, timeout — a deploy restart
  killing the in-flight command is the live case) records the failure with its attempt count and
  retries up to five times at `60 s x attempt` backoff; the audit's per-window uniqueness now
  exempts `failed`, so every attested attempt is a visible row with its reason. A real refusal
  (survivors, unprobeable node, unreadable status, non-zero stop/start, unhealthy) still keeps the
  window closed. Schema v28 adds `last_retryable`/`last_attempt_at` to `fence_gaps`. Schema v29
  backfills `last_retryable` for failed gaps whose stored `last_error` is the transport-interruption
  class, records the backfilled count in `schema_migrations`, and leaves workload refusals at 0.
- A fence's recorded workload name, checks and commands are editable in place. `PATCH
  /api/fences/<id>` accepts only `name`, `start_command`, `stop_command`, `gone_check`,
  `healthy_check` and `reason` (plus the audit `actor`), refuses every placement field by name
  (nodes, workload label, kind, purpose, release state), and rejects an empty or non-string value.
  The hold, node set, workload kind and fence reason stay put, so a production serve's stale
  workload identity is corrected without a delete/recreate window in which its nodes become
  placeable. Each edit appends an `edit` row to the append-only `fence_audit_log` (schema v27
  rebuilds it with `lease_id` and a `detail` carrying the changed field names and their before/after
  values) and a `fence.edited` event. New sparkrun workload records derive their `gone_check` and
  `healthy_check` when blank: a fixed-string match on the recipe.s trailing `<name>.yaml` path
  component (status prints recipe paths, not `@registry/name`; a bare `@registry`
  prefix matched any arm), with gone as the positive form of health — exit 0 only when
  `sparkrun status` succeeded and the recipe is absent, so an unreadable sweep is never "gone".
  `GET /api/fences` and `GET /api/fences/<id>` read fences without going through `GET /api/fleet`;
  the Fleet page's per-fence form and `autofactory fleet fence-edit <id> [--name …] [--start-command
  …] [--stop-command …] [--gone-check …] [--healthy-check …] --reason …` write the same route, and
  a save redirects to the refreshed page with the new values and a plain status line.
- A Discovery card can request one bounded agent review. The card's button, `autofactory review
  <item-id>` or `POST /api/items/<id>/review` claims the card and spends one `discovery_review` turn
  ($0.50 / 600 s, `@task`) that may read, grep, find and search the web but never write. The verdict
  either retires the card in the same step with a cited reason or rewrites exactly `rationale`,
  `existing_recipe` and `why_not_duplicate` under guards (non-empty rationale, prose hygiene scan, at
  most one scanned live arm, the two fields consistent) in one CAS write that audits before and after
  on the item's event stream. A failure leaves the card untouched and counts, and at three it says
  decide manually. A claim TTL of the time cap plus five minutes makes one click one turn, and the
  orphan sweep skips review runs. Manual only: no schedule, and no re-review on edit.
- A Discovery card can supersede the recipe it replaces. The card may carry `spec.supersedes`
  (`recipe_path`, `served_model_name`, `why`); `discovery_screen.validate_supersede` validates it at
  creation against nine refusal codes (`malformed`, `missing_reason`, `wrong_card_kind`, `same_path`,
  `missing_recipe`, `retired_only`, `no_served_id`, `served_mismatch`, `claimed_elsewhere`), stores a
  refused link as `spec.supersede_refused` and lands the card unlinked, and a validated link is the
  only override of an `already_published` screen rejection. Pre-Production re-asserts the authored
  recipe's served id before a boot is spent and refuses a re-pin or maintenance card naming another
  arm's file. On ship, Inclusion validates the whole swap and lands one commit: the new recipe, the
  old file in `attic/<lane>/` with a manifest entry, the removed root README row and lane footnote,
  and the old arm's mods and Dockerfiles that no other tracked file names. The `supersede` decision
  class (`autonomy.py`) is off by default.
- The Budget page graph tracks spend over time instead of repeating the header projection. A
  selectable range (hour, day, week, month, quarter, year) renders a dense bar series from the
  new `GET /api/spend/history?range=…` and reloads on a plain link, no JS. The series is backed
  by the derived `spend_rollups` table (schema v26: one absolute row per day/week/month bucket
  holding spend, reserved owner-gate cost, turn count and item count) seeded by an idempotent
  migration backfill and refreshed by the seeded `spend-rollups` scheduled task (300 s). Closed
  buckets come from one indexed rollup read; the open bucket and the 24-hour range are bounded
  raw reads, and a missing closed bucket falls back to one grouped raw pass. `stage_runs` stays
  the raw ledger (rollups are never authoritative) and raw rows are kept for audit. The header
  band keeps its projection line.
- A paused queue deploys itself. The seeded `self-deploy` scheduled task (300 s interval, on by
  default under `[scheduler.self_deploy]`) runs the deployed checkout's `autofactory-deploy
  --apply` when the scheduler is paused and `deploy-pending.json` is pending, with the drain, backup,
  restart and verification left in that script. The child runs in a transient systemd scope so the
  restart it performs does not kill it, and its output is captured under
  `<state_dir>/logs/self-deploy/`. It is bounded: one attempt per head per `retry_after_s` (default
  900) and at most `max_attempts_per_head` (default 3), after which the row records a
  `self_deploy_failed` event naming the head and the deploy's last lines. A live
  `deploy-in-progress.json` blocks it; a killed window's dead-pid marker does not. A pause the deploy
  did not create stays in force. The Scheduled row shows the last check, last attempt, the outcome
  (`updated <old>-><new>`, `refused: …`, `failed: …`) and the deployed head; a landed deploy is
  recorded by the next daemon start, because the restart kills the task that started it.
- Mechanical merge repairs share one card per failure class. A blocked check is
  classified (`pr_body`, `stated_counts`, `lint`, `hygiene`, a `rebase_clean`
  conflict, else `other`); batchable classes join an unstarted backlog repair
  card up to `[scheduler.repair_batch] batch_size` (default 4, `enabled` default
  true) instead of one card per PR. The card names its class and members, the
  authoring turn does one commit and push per branch with its own evidence, a
  member needing judgement is dropped with a reason and its own card, and the
  card closes `done` when every member is fixed, dropped or skipped. A batch
  member's landing never retires the card working the others. `enabled = false`
  keeps the per-PR cards exactly as before.
- The PR reconcile pass keeps GitHub's merge queue full instead of landing one PR per merge-lane
  slot. Every open factory PR that is green, mergeable, non-draft and whose owner is done is
  enqueued in the same pass with `gh pr merge --merge --auto`, bounded by the free slots of
  `scheduler.merge_queue_depth` (default 20, the queue's configured depth) minus the entries and
  pending arms GitHub shows. The queue still merges one merge group at a time, so this buys a
  continuously fed queue and fewer rebase retries, not parallel merges. Per-PR queue state lives
  in `pr.merge_queue_enqueued|entered|ejected|rearmed` events; an ejection records its reason and
  is re-armed once only after the branch moved, and a second ejection goes to the merge-job lane.
  `GET /api/prs/reconcile` reports `queued_before`, `armed_pending`, `free_slots`, `enqueued`,
  `merge_group_seconds` and `drain_minutes`, the PR board shows each row's queue state, and
  `scheduler.merge_queue_fill` (default on) switches the pass off. Fail-closed: no readable rules,
  queue membership or required `gate` check means nothing is armed.
- An operator can delegate a scheduler resume. `autofactory scheduler resume --grant --instruction
  "<text>"` mints a single-use grant (default 12 h, `[scheduler.resume_grant] ttl_s`), prints the
  token once and leaves the queue paused; an agent spends it with
  `POST /api/scheduler/resume {"intent": "<token>"}` or `scheduler resume --intent "<token>"`. The
  grant records the operator, instruction, `grant_id` and expiry; `scheduler.resumed` names the
  consuming actor plus the operator and instruction, never the raw token. Expired and reused grants
  are refused as `scheduler.resume_refused_intent_expired` and
  `scheduler.resume_refused_intent_used`; missing or unknown tokens keep
  `scheduler.resume_refused_missing_intent`.
- The `watch` worker decides. On an acting pass (`watch run --apply`, or the board's run-now with
  `apply`), each repairable finding gets one bounded `omp` turn that may pick the finding's one
  allowed repair or decline; the repair still checks its own precondition, a decline or a refused
  answer leaves the row open for the existing two-agent escalation, and the timer path still spends
  nothing. The answer is validated strictly (`finding_key`, `action`, `reason`, `evidence_keys`,
  `confidence`; anything else refused), and a foreign key or a repair outside the finding's own
  allowlist repairs nothing. Bounds live under `[watch.decisions]` (`timeout_s` 900, `budget_usd`
  $0.25 per decision, `pass_budget_usd` $1.00 per pass; a typo or a pass budget below one decision
  refuses start). A pass reserves one worst-case decision before spending on it and stops before
  the next row when the remainder cannot pay one more, recording `decisions_stopped:
  "pass_budget"`, the amount spent, and the rows left; a turn over its time or money ceiling
  repairs nothing and records `timeout` or `budget_exceeded`. Every call is a `stage='watch'`,
  `run_kind='watch'` stage run on the finding's work card with its cost, model, provider, and the
  decision, so the pass spend is in the money record. The run table is rebuilt once on the next
  start to accept the widened stage and run-kind CHECK; rows are preserved, and no card can hold
  the `watch` stage. The command-line watch context now builds the same runner and live role store
  the daemon does.
- Three inert configuration notices join the watch pass. `role_default_fallback` leaves one
  standing warning per missing role setting — a stream row while any of its steps falls through,
  then one per streamless step (eight on a fresh install, each naming the generic default, and none
  for a step inheriting a configured stream); `role_default_missing` is informational for a worker
  that resolves to no slot at all; `stage_budgets_unconfigured` is informational while no
  `[omp.stages.<name>]` budget is written. None of the three is ever repaired, escalated, or
  decided, and the watch snapshot now carries the live role choices and resolution.
- Fences can book gaps. Schema 23 adds `fence_gaps`, an append-only `fence_gap_audit`
  whose UPDATE and DELETE are blocked by triggers, and `leases.workload_json` for the
  workload a fence protects; an existing database gains the column and both tables on
  initialize. A gap lifts its fence only while it is open and inside its scheduled
  window (one-time, or a weekday recurrence in a named timezone with cross-midnight
  allowed), so every placement path now asks one store helper, and a reservation may
  name a fenced node only when a gap is scheduled for that fence. Creating a gap on a
  fence with no recorded workload is refused with `no-workload`.

- Gaps now run themselves: a one-minute `gap-sweep` scheduled task opens a due window by
  probing every fenced node, then stopping the recorded workload and proving it gone before the
  fence steps aside. An unreadable probe is a failed open that keeps the fence protecting and is
  persisted to the node row (so the fleet board shows it): an ssh `no_probe` retries inside the
  window like any transport interruption, while a `docker ps` error or empty probe output is a
  refusal with no retry, and a BeeGFS-degraded probe that still lists containers does not block.
  At the deadline the sweep drains loans (one informational record, no alarm) and starts the
  workload back,
  retrying a failed start at most five times. A finished (idle) or cancelled gap no longer blocks
  the next booking on the same fence; a gap still opening, open or closing, or holding an
  uncancelled future window, does. Durable state reconciles from a daemon restart,
  unfencing is refused while a gap is opening, open or closing (even with force) and cancels an
  idle or failed schedule in the same transaction, and a fence accepts a typed workload record
  (kind, name, stop and start commands, gone and healthy evidence, optional port) through the
  API, `fleet fence` flags and the board form. The watch pass gains a `gap_state` detector:
  stop and opening problems warn, a draining close is informational until a configurable
  `gap_drain_alert_s` (six hours by default), a missed window is informational, a failed open
  (including an unreadable pre-open fleet probe) warns with the fence still protecting, and a
  serve restart that fails all five attempts after the window opened is the only critical; a
  failed open never is.

- Gap booking gets its operator surfaces. `fleet gap add --fence <id> --start ISO --end ISO
  [--days mon,tue --from HH:MM --to HH:MM --tz ZONE --until ISO] --reason …` sends the same body the
  API takes, `fleet gap list` prints every booked gap with the audit tail, and `fleet gap cancel
  <id> --reason …` cancels one; `POST /api/gaps` answers a refusal as a 400 whose `detail` is the
  stable reason (`no-workload`, `end-not-after-start`, `incomplete-recurrence`, …),
  `DELETE /api/gaps/<id>` cancels, and `GET /api/fleet` now carries `gaps` and `gap_audit_log`.
  Each permanent fence's card on the board gets a compact schedule form and its booked state, an
  appended gaps table cancels a window, and a gap audit tail sits beside the lease list.

- Reservations and permanent fences rank by origin first: an operator hold (CLI `fleet reserve` /
  `fleet fence`, or the board forms) outranks every agent hold (an item's own claim); inside a class
  the order stays requested node count descending, then request time ascending, then id. Both are
  greedy — a hold takes its full node set or nothing the moment all of it is free, never evicts a
  running lease or stage, and a queued fence becomes a permanent production fence as soon as its
  nodes free. A partial free set takes nothing and records a bounded
  `blocked-by:<node>:<holder>` reason. `GET /api/fleet` and `fleet status` show each pending hold's
  `priority_class`, `position`, blocking nodes and that reason. Internal leases are unchanged.
- A seeded `repo_sync` scheduled task (600 s) keeps a long-lived working clone on its remote
  branch: agent sessions sometimes leave the operator's copy checked out on their own branch, and
  this task returns it. A clone on another branch with no tracked modifications is `git switch`ed
  back (untracked peer scratch never blocks) and the detail records `restored-from:<name>`; an
  off-branch clone that is also dirty is left alone with `off-branch:<name> dirty:<n> paths`, and a
  switch git refuses is `switch-refused:<stderr>`. It is opted in per host by a new `[repo_sync]`
  config table (`enabled`, `path`, `remote`, `branch`; no clone path in tracked code) and disabled
  by default; `enabled` is re-applied to the row at every daemon start. After the restore it
  fetches the branch into `refs/autofactory/repo-sync/<branch>` and fast-forwards with
  `git merge --ff-only` only when HEAD is on that branch, no tracked path is modified and HEAD is
  an ancestor of the fetched tip; every other state is refused with its reason (`dirty:<n> paths`,
  `diverged`, `fetch-failed:<rc>`, `merge-failed:<rc>`) in the task row, and the clone is never
  force-checked-out, reset, stashed, cleaned or rewound.

- `autofactory deploy update` runs the pending activation from the CLI: it refuses when no
  `deploy-pending.json` exists (exit 2, naming the path), `--dry-run` prints the target sha
  and unit names without acting, and otherwise execs the deployed checkout's
  `autofactory-deploy --apply` and propagates its exit code, so drain, backup, restart,
  verification and pause handling stay in that one script.

- A non-interactive actor may self-release the scheduler pause it wrote itself. `FactoryScheduler`
  now records the pause reason beside its actor and, on resume, lets the same actor with the same
  reason lift the pause without a minted intent; the deploy command keeps its actor-only path.
  Human-surface actors (`operator`, `tui`, `web-ui`, `cli`, `web`, `viboard`, `board`, `human`)
  and unattributed/`unknown` pauses still require a human-minted one-time intent, so an agent
  stampede guard pause no longer stalls until a human intervenes while a body-supplied human
  claim stays refused. A successful self-release is audited as `scheduler.resumed` with
  `self_release: true`, the pause actor and the pause reason; a refused one writes
  `scheduler.resume_refused` with `pause_reason`. A repeated pause no longer rewrites the
  existing attribution (it is audited with `changed: false` and keeps the original actor, source,
  reason and timestamp).
- Re-pin promotion is budget-driven. `[scheduler.repin]` ceilings (`per_tick`, `per_day`,
  `max_in_flight`) are configuration with one env override each (`AUTOFACTORY_REPIN_PER_TICK`,
  `AUTOFACTORY_REPIN_PER_DAY`, `AUTOFACTORY_REPIN_MAX_IN_FLIGHT`) that wins over the file, but
  they ship at `0` = no ceiling, so the operator spend budget is the only stop: a card is
  promoted while the window's remaining money covers its expected cost, and refused with
  `budget_exhausted` (detail carries `remaining_usd`) when it does not, or when no `total_usd`
  is set so the remaining money is unknown. The loader refuses a negative, a per-tick above a
  non-zero per-day and a non-integer env value instead of clamping; a `cap_in_flight` refusal
  names the binding ceiling, its value and its source, and `/api/status` carries `repin_limits`
  with `null` for each budget-driven ceiling, `budget_driven`, and the budget's `remaining_usd`.
  The spend page shows the remaining budget beside measured spend.
- Re-pin promotion groups cards by pin. Cards that resolve to the identical pin move (same
  field, old and new value) promote as one measurement: the owner takes the boots and the others
  are linked into it (`spec.repin.group.owner`), each still shipping its own recipe PR. A linked
  card's Performance Assessment boots nothing — it waits for the owner's measured receipt and
  advances on it — and its ship gate reads the owner's receipts, refusing `link_pin_mismatch`
  when the two pins differ in any field. The per-tick, per-day and in-flight caps count
  measurements, not cards, since a link spends no fleet capacity. Only the measurement owner can
  be retired; a linked card resolves by shipping its PR.
- Performance Assessment measures the surface each arm actually serves. A media-lane arm on
  a runtime with no media task runner (llama.cpp) is measured by the text ladder
  (`perf.measured_lane_kind`) instead of raising inside the readiness callback, and the
  decision lane's ladder speaks `/v1/systemone` (the surface those arms serve; a chat POST is
  refused 501), probing once and naming the URL, status and body on failure. `oom_verdict`
  `unknown` measures only a runtime with no OOM attribution source (llama.cpp), and only with the
  executor's recorded `oom_no_source_reason`; a runtime that can attribute OOM (vLLM/SGLang) must
  reach `clean`. `earlyoom-terminated` and `cgroup-oom` fail for every runtime. Re-pin pairing and
  the ship gate compare the lane's own unit, so a decision arm's req/s cells can be paired and
  approved.
- An `intake` policy turns the `discovery` holding stage into work on a human-set budget:
  `[scheduler.intake]` (`enabled` off until a human turns it on, `per_tick` 1, `per_day` 8,
  `max_in_flight` 8, `kinds`, `min_age_s` 3600) promotes aged `discovery` cards in
  `(priority_tier, created_at)` order each tick, each one entering the stage its kind's pipeline
  begins at — `fit_assessment` for `model`/`runtime`/`combo`/`repin`, `backlog` for support
  `maintenance` — so a promotion can be dispatched by the same tick. Every decision is written to
  `spec.intake` on the item with its reason and actor `scheduler:intake` (once per changed reason),
  promotions also append `item.intake_promoted` for the per-day cap, and the last pass is reported
  under `intake` in `GET /api/scheduler/limits`. It refuses merge-lane cards, duplicate subjects,
  missing recipe files, shapes the fleet cannot hold, unlanded support deploys, unresolved gates
  and a stopped budget; disabled, it makes no writes at all.
- Re-pin promotion screens the tracked recipe first: `workspace.run_recipe_validate`
  (`sparkrun recipe validate --json` plus the tracked-text guards) runs before a Discovery card
  is promoted, and a failing recipe refuses with `spec.repin.refusal = validation_failed` carrying
  the error code, path and line. A pinned recipe that fails validation in Pre-Production no longer
  burns retries: the card records `spec.repin.validation_failure` and goes to troubleshooting with
  the parsed error.
- A shipped re-pin's superseded image and model revision become reclaimable, and a safe pass
  frees them. `inclusion` records the diff from the approved ship gate's `details.repin.pin` into
  a `reclaims` row (schema v19) at ship time; the `gc-sweep` reclaim leg (same hourly task, no new
  timer) reclaims a row only when it is older than `[gc] reclaim_grace_hours` (24 h default), no
  tracked file still references the old value (`git grep` covers `attic/`, docs and tests) and no
  live recipe pin equals it. Images are removed per node by their local id only when the image
  carries the recorded digest and no container uses it; HF revisions go through `hf cache rm`;
  registry packages are never deleted. The row moves `pending -> reclaimed` with node, bytes and
  command before the deletion and to `failed` with the error otherwise, and a receipt records the
  per-node freed bytes and the pool `df` delta. `autofactory gc run --dry-run` prints candidates,
  the reference scan and estimated bytes.
- One autonomy view model for every operator surface. `autonomy.overview(store, db, budget=...)`
  composes the gate-type masters, the extra switches and the decision classes once — composite key,
  label, effective on/off, executable flag, enablement text and live holdings (count, three titles,
  remainder) — from `AutonomyStore.report()` and the resolver's own `decision_class`, and the web
  panel, the TUI Autonomy screen and the new `autofactory autonomy` / `autofactory autonomy set
  <key> on|off` command all render those rows. The TUI table gained the Held column and now lists
  the gate types and switches too; `GET /api/gates/autonomy` carries the rows as `overview`. The
  parity test drives one fixture DB plus one policy file through all three surfaces and proves a
  flipped class moves them together; a non-executable class (`ambiguity`) is refused by the CLI and
  the TUI from the same executable flag the web form uses.
- A re-pin's ship decision has its own decision class (`repin`, off by default) and an
  evidence gate. The gate producer records `details.repin` when a re-pin item's
  `ship_or_retire` gate opens: the item spec's resolved pin diff, the newest boot receipt, a
  quality cell with its recorded band (or the lane's `quality.not_applicable`), and the
  candidate receipt's same-window `throughput.paired_baseline`. Turning the class on approves
  only a card whose receipts prove a healthy boot of the new pin, a quality score inside its
  band, and a decode cell inside tolerance of the paired baseline; every other card stays and
  records one stable refusal (`missing_pin_diff`, `missing_boot_receipt`, `boot_unhealthy`,
  `missing_quality_cell`, `quality_regression`, `missing_paired_baseline`,
  `performance_regression`). A retire recommendation is unchanged. Because
  `ship_or_retire` and its class were both on, a future re-pin `ship` card now pends until an
  operator turns `repin` on (the one re-pin ship gate on record, a retire, keeps its class).
- All four pieces of that evidence are now produced without an agent, and the class also ingests.
  With `repin` on, `repin_ingest.promote_repin_discovery` runs each tick and promotes executable
  re-pin cards out of Discovery to `fit_assessment` — one per tick, four per day, at most two in
  flight, stalest pin first — refusing on the card with `needs_agent`, `duplicate_pin`,
  `recipe_missing`, `budget_exceeded`, `nodes_unavailable` or `cap_in_flight`. The census writes the
  resolved pin diff onto the card at creation, or records `spec.repin.preparation =
  "agent_resolves_pin"` when the finding has no resolved value. Pre-Production applies the card's
  pin to the recipe in its clone before the authoring turn and refuses an authored file that lost
  it (`repin-pin-not-applied`). Performance Assessment records the pin the booted recipe names
  (`image_digest`/`model_revision`) and, for a re-pin chat arm, boots an ABBA pair on one lease and
  host — candidate, baseline, baseline, candidate, the baseline being the same recipe reverted to
  the card's old pin — averages each rung, stamps `throughput.paired_baseline` with
  `design=abba`, and takes each quality band from the baseline's own score minus the stated
  tolerance (5%, or the item's `spec.repin.tolerance_pct`). A pair that cannot be built or does not
  complete is an unmeasured run that retries, never a card parked at the gate.
- A headless `watch` pass on the scheduled-task machinery (300 s, 300 s timeout, due at startup,
  schema v16 `watch_findings`). Ten pure detectors over one snapshot cover a stalled item, a dead
  run, a repeating failure, a stage loop, an orphan lease, a stray pause, deploy drift, a broken
  cadence, an aged gate and capacity. The run evidence ladder reads the run's heartbeat, exact-name
  container state per rank, the serve probe, the launcher pid and non-log progress; a silent log is
  `quiet`, an unresolvable run is `unresolvable`, and neither is ever dead. Four allowlisted
  repairs refuse outside their precondition (off by default until a live report-only pass is
  compared); everything else opens one resolver pair per finding key. An eleventh detector,
  `shared_checkout_off_main`, reads the operator's shared clone (`[watch] shared_checkout_path`,
  default `~/src/sparkrun-recipe-registry`) with two bounded `git -C` calls and warns off main,
  critical when also dirty. The timer records and closes findings only; repairs and resolver pairs
  are explicit. `autofactory watch run|findings|escalate`, `GET /api/watch?state=` and a read-only
  Watch page expose it.
- Fleet reservations are first-class queue entries above ordinary dispatch: a reservation is
  ranked by requested node count descending, then `requested_at` ascending, with its id as the
  final tie-break, and it takes free nodes incrementally as they free. A later reservation or an
  ordinary allocation may not take a node an earlier pending reservation can still use; the refusal
  names the reservation and the node it waits on. A live lease is never preempted, and TTL expiry
  releases unlaunched holds while leaving a boot-held lease to the verified reaper. `autofactory
  fleet reserve` accepts node ids or `--node-cost`, and `GET /api/fleet` lists reservations.
- A run's live log is now a receipt artifact with an instrument behind it: channels persist
  `<receipt>/run.log` (formerly `remote-stage/live-arm.log`) with `run.offsets.json`,
  `run.heartbeat.jsonl` and a `run.log.owner` claim. Each heartbeat carries per-source bytes/lines/
  offset/age, the fleet-probe node verdict (`sparkrun cluster status --json`, never a tailer's ssh
  failure), container and serve-child state, the serve child's cumulative `io` counters, the
  launcher rc and the rotation count; terminal frames carry `state`/`reason`. Reconnects resume at
  the persisted byte, rotation renames to `run.log.1` instead of truncating, and a live claim
  refuses a second tailer.
- The watch ladder now ends two boot shapes that used to sit `quiet` until a human noticed. A live
  serve child that moved neither its log nor any rank's `io` past the recorded boot-silence band
  (150 s worst case across the 46 boots that reached healthy, `[watch] boot_silence_s`) is
  `stalled`, and the node's own `earlyoom` SIGTERM of the engine for the boot window is `dead`
  with `oom_verdict: earlyoom` and the matched syslog line — the keep-alive container reading
  `Up (healthy)` no longer hides it. Both are critical `dead_run` findings; the allowlisted
  `fail_dead_run` repair fails the run (`watch_stalled_run`/`watch_dead_run`) and re-queues the
  item, so the row leaves `running` instead of holding the queue; before it fails the row it stops
  the run's recorded boot (the executor's launcher-stop plus scoped `sparkrun stop` and
  zero-survivor re-probe) and releases the lease only when no container survived, recording
  `output.teardown` — an unverified stop keeps the lease for the orphan-lease repair. The
  `fail_fatal_run` repair (`log_run_fatal`) takes the same teardown before it fails the row as
  `watch_fatal_line`, so a fatal line can no longer leave its boot up and its lease held. The
  supervisor's own sweeps take that teardown too: a stalled run, a run whose item left `running`,
  and an orphan run the startup sweep closes each stop the recorded boot and release the lease
  before the row is finished, with the release reason naming the sweep and the run, and an
  unverified stop keeps the lease for the orphan-lease repair. A Discovery review or intake-stage
  run is left open by the supervisor's orphan sweep, because its card stays queued while the review
  runs and the item's status is not evidence the run died; a genuinely orphaned run is still
  closed. An
  unreadable syslog or a missing io counter fails closed and never invents a verdict.
- The queue viewer reads those receipts itself: `L` opens an index of every `<receipts>/<item>/<run>`
  with its `tools/run-log-state.py` verdict, the run's persisted log with follow/page/top/re-read, and
  the last heartbeat's container, serve, node and probe age on the state line beside it. The verdict is
  the tool's own rule loaded as a module, never a second implementation.

### Changed

- The TUI's caps screen (`c`) lists the discovery track and its three stages: the track row
  shows its inert cap (`(inert)`, nothing on that track dispatches), the scout shows its
  schedule and both intake stages their live per-tick/per-day/in-flight ceilings and queue
  depth. Those rows are read-only there — the stage-policies document is edited on the
  discovery screen, which the same screen opens with `d` — and `GET`/`PUT
  `/api/scheduler/limits` now carry the discovery stages so the rows stay live.
- The daemon's `deploy-check` runs every ten minutes instead of hourly, on its own worker. A watch
  pass that overran its 300 s timeout held the single shared worker and delayed the check that
  detects a merged fix from 04:44 to 05:26 on 2026-12-14; a row still at the old 3600 s seed
  migrates once at startup, and any other interval is the operator's and is left alone.
- A re-pin ships itself under the owner's rule, with no per-card approval step. The `repin` class
  ships on by default; `repin.decide` approves a resolved pin whose own receipts prove a healthy
  boot on the new pin, a quality cell inside its band and a same-window paired cell inside the
  item's tolerance, and every other outcome is now terminal: the gate resolves `REJECTED` with
  `details.repin.refusal = {code, detail}`, the note names the code, and the card retires when the
  gate is its last blocker. Inheritance is gone — no card boots another card's pin: cards on one
  pin each promote and each run their own ABBA pair, a card left at `inclusion_assessment` with a
  `spec.repin.group` and no receipt is requeued to `fit_assessment` once by
  `repin_ingest.requeue_unmeasured`, and `link_pin_mismatch` no longer exists. Pre-Production
  stages the pin as a workspace-only `zz-<stem>-retest.yaml` probe (recorded as `spec.retest`),
  the boot and the receipt follow the probe while the receipt names the shipped path, and the
  ship PR edits the shipped recipe's pin line only. `levels.retest.per_item` (default 1, `0`
  allowed) replaces `RETEST_CAP` and bounds a card's own boots; a spent allowance refuses
  `retest_budget_spent`. A refused pin's census key is kept, so it never re-lands.
- A re-pin can declare the CVEs its pin patches and have them verified. `metadata.security.cves`
  is carried onto the card by census check H (no fetch); `security.py::verify` resolves each CVE
  against GitHub advisories (`cvss.score`) and the CISA KEV catalog with a 24-hour,
  source-and-field-stamped cache beside `factory.db`, and only verified evidence widens the
  regression band — `2 + (cvss - 7)` at CVSS >= 7.0, 5 more for a KEV hit, ceiling 15%, base 5%
  otherwise. A declared CVE with no resolved advisory refuses `missing_security_evidence`, and a
  recorded band above the recomputed policy band refuses `security_tolerance_exceeded`. A shipped
  security-tolerated regression writes `metadata.security` (with `evidence[]` and `regression`)
  and a `## Security re-pins` bullet in the lane README.
- The merge-repair cap is optional and no longer shipped. `scheduler-limits.json` may omit
  `merge_repair` or set it to `null` for unlimited (the fresh-install default), a positive integer
  still caps repair starts with skip reason `at_repair_limit`, and `0` still stops them so an older
  daemon reading the file keeps its meaning. Negative values are refused naming the key.
  `GET /api/scheduler/limits` reports `merge_repair: null` plus an explicit `repair_cap:
  "unlimited"`, and the caps screen says "unlimited" in words. Budgets and the other caps remain
  the only limits on repair work.
- The merge-lane cap is optional and no longer shipped. `merge_lane_cap` (in `[scheduler]` or as a
  live `scheduler-limits.json` key) may be absent or `null` for unlimited (the fresh-install
  default), a positive integer still caps merge jobs with skip reason `at_merge_lane_limit`, and
  `0` stays refused because it has no stop meaning for merges. Negative values are refused naming
  the key. `GET /api/scheduler/limits` reports `merge_lane_cap` plus an explicit `merge_lane:
  "unlimited"`, and the caps screen says "unlimited" in words. Merge dispatch is single-flight:
  only one `merge_pr` job runs at a time, while other queued merge jobs stay queued with skip
  reason `merge_in_flight` and no version transition, so they no longer bounce through
  running/deferred or contend with a prepared batch for the merge lock.
- The board receipts page hides receipts whose item is drained (dismissed or
  retired) by default and states the count with an include link
  (`?include_drained=1`). `GET /api/receipts` gained an optional
  `include_drained`; with the param absent its payload is unchanged.
- An agent stage run's live log shows the whole conversation, not just tool calls. Each `omp`
  event is rendered with its kind — `assistant:`, `thinking:` (marked as thinking), `tool:`,
  `result:` (bounded with an explicit `[truncated N bytes]` marker), `error:`, `notice:`,
  `usage:` (per-turn tokens and cost), the child's `stderr:`, and any unknown event type as
  `event:<type>:` with its payload — and a stage run is framed by a `runner: factory start`
  line (stage, item, run id, model, prompt size, limits) and a `runner: factory end` line (exit
  code, duration, turns, tokens, cost). The transcript keeps every byte, so the truncation
  markers never lose evidence. A stage run's DB progress events stop at 512 KiB with one event
  naming the transcript, and the log panel states when it shows only a file's tail. `tools/
  run-log-view.py --log <transcript>` renders the same kinds with `--kind`, `--no-thinking`
  and `--results` filters; a plain `run.log` view is unchanged.

### Fixed

- A zero stage cap (`caps.stages.<stage> == 0`) is now an absolute stop for that stage's
  autofactory dispatch paths: ordinary stage dispatch, `queued_no_run` forced turns
  (`wait_force_turn`) and merge-repair cards at that stage no longer bypass it, and neither does a
  zero `merge_repair`/track/global cap for a forced turn. Positive or absent (`null`/unlimited)
  caps keep their existing forced-turn and repair exemptions, and the mechanical merge-job and
  asset lanes stay exempt.
- Merge-queue ejection handoffs no longer strand a PR: `health.resolver_candidates`
  publishes the active `merge_queue_ejection` case while its merge job owns it, so the
  resolver sweep cannot clear it seconds after opening; retiring, dismissing, clearing
  or exhausting the case clears the job's `queue_resolver_case` and re-queues a blocked
  job for fresh evaluation/repair, and stale or `unavailable` markers no longer make
  reconcile or the wait sweep skip forever. Reconciled merges run the batch member
  completion bookkeeping so a batch whose members merged outside the worker records
  `merge_batch.completed`; merge routing accepts owner-ready non-factory PRs and keeps
  operator Merge-button jobs eligible without the policy owner gate while preserving
  fail-closed draft/closed/unknown-owner and fork checks.
- A timed-out remote benchmark no longer leaves an orphaned `sparkrun benchmark`
  process holding the state-directory lock for the next pass. Performance Assessment
  runs the ladder in an owned `setsid --wait` process group with recorded PGID,
  boot id and starttime markers, and on SSH timeout/no-probe issues one bounded
  verified TERM -> KILL cleanup and records `remote_cleanup_state`/detail. A
  terminal cold timeout skips preheat and the warm pass (and quality eval/refusal),
  preserves `transport_error` alongside stderr instead of letting progress stderr
  hide the timeout, stops the ladder harvest before downloading a live run's logs,
  and is refused as unmeasured with timeout/cleanup evidence in the receipt and UI.
  Unconfirmed cleanup fails closed with no requeue and a `benchmark_timeout`
  technical `FAILURE_TRIAGE` gate; confirmed cleanup keeps the normal capped retry.
- A self-deploy pause request timeout no longer aborts the deploy and strands the scheduler
  paused. `autofactory-deploy` treats the pause call as idempotent: after an HTTP timeout it
  re-reads `/api/status` (falling back to `scheduler-state.json` and recent `scheduler.paused`
  events) and continues the drain only when the pause is attributed to `autofactory-deploy` with
  the requested drain reason; a timeout without that pause, another actor's pause, or a real HTTP
  error still refuses the restart.
- Every stage child inherited the operator's omp `advisor` runtime, whose second
  model ran full tool loops against the same `--max-cost` as the stage turn. The
  stage-local `--config` overlay now disables `advisor.enabled` beside
  `bashInterceptor`, so a bounded triage or pipeline turn cannot be aborted as
  `budget_exceeded` after spending nearly all of its cap on advisor calls.
  Technical self-repair gate approvals also no longer count as troubleshooting
  or support cost-episode boundaries, so a repeated failure cannot restart its
  attempt and deadline bounds and churn until the item budget is spent.
- The auto-update completes while the scheduler is paused: untracked files in the served checkout
  (such as a fit run's scratch lane directory) no longer make `deploy-check` raise
  `worktree_dirty` or make `autofactory-deploy` refuse before pausing. Tracked edits still refuse;
  untracked files are reported and left in place unless the incoming tree tracks the same path, in
  which case the deploy moves them to `<state_dir>/deploy-untracked/` before the fast-forward. The
  operator's pause actor and reason survive the restart untouched, and no work dispatches while
  paused.
- The `watch` scheduled task runs on its own worker, so a long watch decision turn no longer holds
  the shared scheduled worker for up to its 900 s bound and delays `self-deploy`, `spend-rollups`,
  and other periodic work.
- The web badge and the TUI queue header now show one truthful update-pending state. The TUI
  header is one clipped row and appended the indicator after the health banner, where a long
  banner pushed it off screen; it now leads with the indicator and strips a stale copy from the
  banner. `/api/status` reads the deploy files directly instead of a cached health snapshot, and
  the remote-tip cache records the deployed head and ahead/behind verdict so a cached read keeps a
  rolled-back remote not-pending and refuses a cache written for a different deployed head. The
  deploy script's marker/cache clear returns both surfaces to not-pending.
- Discovery no longer refuses a documented FP8-weight/FP4-expert hybrid as a
  `quant_dtype_conflict`, and a later build of a shipped family is refused `supersede_required`
  (no evidence signal required), so an accepted `supersedes` link (already the
  `already_published` override) lands it through the sweep and intake.
- The watch ladder resolves a perf boot from the artifacts it really writes. A perf stage's row
  names `<receipt>/run.log`, but every leg writes `legs/<leg>/run.log`, its heartbeat, the launcher
  pid and the leg receipt one level deeper, so both live runs read `unresolvable` (heartbeat absent,
  container and launcher unknown) instead of quiet or dead. The newest leg is now the run's evidence
  (fresh frame → quiet, stale frame with no progress → dead), a verification stage's `receipt.json`
  row resolves the `run.log` beside it, an omp transcript keeps its own path, and a run with no
  artifacts at all still reads the honest coverage gap.
- A `self-deploy` refusal for a live stage run is recorded in `self-deploy.json`. The gate returned
  before the state write, so the file stayed at the previous attempt's `attempting` and never named
  the refusal; it now records `refused` with the live run ids it named.
- A parked item is no longer reported as a stuck resolver anomaly. `PARKED` is an explicit hold
  (operator pause, resolver eviction or the support attempt bound) already surfaced by
  `health.parked_items`; only a `BLOCKED` working-stage card with no pending gate or live run opens
  a `stuck` case, so a deliberately parked card cannot keep spawning resolver work.
- A re-pin card whose measurement group carries a pin but no `owner` — the shape promotion
  writes — measures its own pin again instead of failing `link_pin_mismatch`. Performance
  assessment and the ship gate's evidence block now treat a group as linked only when it names a
  measurement owner, so a solo owner boots and measures normally while a genuinely linked card
  still waits for its owner and still refuses a drifted pin by name.
- An `omp` stage prompt rides on the child's stdin instead of argv. The discovery sweep's census
  injection outgrew `ARG_MAX`, so every sweep died `exec_error` with `[Errno 7] Argument list too
  long` before omp started; a 2 MB prompt now reaches the turn byte-identically and only flags ride
  in the argv.
- A deploy window now owns its fence, its record and its deadline. The drain and the post-restart
  audit count dispatches, not handler-spawned turns: a `run_kind='watch'` decision turn neither
  holds the drain nor aborts the window, and the audit names it as a non-fatal note. A
  post-restart audit failure records the activated head and restores the pause state it found
  instead of leaving `deploy-state.json` on the old head with the scheduler paused. A deploy-check
  that lands while the window is live refuses and leaves the marker untouched, and `self-deploy`
  treats a pending revision as pending even with no marker. A paused factory or an overrun watch
  pass spawns no decision turn: the handler checks a fresh pause read and its own deadline before
  each turn.
- The `self-deploy` task updates an idle factory, not only a paused one. With a pending marker
  raised it refused forever unless a person paused the scheduler, while the marker itself kept
  dispatch halted — so an idle factory never deployed. It now runs `autofactory-deploy --apply`
  when the scheduler is paused or when no stage run is live (the script's drain predicate:
  `running`/`triage` status, or an `interrupted` run without its finish stamp); live work refuses
  with the run ids named and is retried on the next tick. No pending marker is `in_sync` rather
  than a refusal, and the task still never pauses or resumes the scheduler.
- A sparkrun fence whose workload identity is a registry recipe now proves it stopped from
  evidence instead of failing in the reaper. `stop_workload` resolves what the fence protects
  from its recorded stop/start commands (the commands that actually act on the workload; the
  `name` field can drift) and leaves a bare task id on the exact-id path unchanged. A recipe is
  matched against the `sparkrun.recipe` label the containers carry and against `sparkrun status
  --json`'s `meta.recipe`, by exact `@registry/name` or the trailing `<name>.yaml` component, so
  no other arm in the lane can match. No match on every fence node is observed stopped; an
  unprobeable node, an unreadable status, or a survivor still refuses and names it. A name that
  resolves by no rule fails with the fence id and the name before any stop runs, and a raised
  lifecycle step is recorded on the gap (last_error, one failed audit row, attempt counted) with
  an opening step leaving `opening`, so a gap that cannot open is visible in its own state.
- Every operator-facing fence path now produces an operator-class hold. `tools/fleet-fence.py
  fence` on a human's terminal mints and sends the same single-use 120 s
  `X-Autofactory-Operator` token `autofactory fleet fence` spends; a piped or agent session, or a
  non-loopback endpoint whose database is not the daemon's, sends none and stays agent-class. The
  fleet page and the CLI help now state that operator-class records intent, not authority: any
  same-UID process can post to the loopback API, so it is not a security boundary.
- The Discovery card's Reject button posts to its own item endpoint again. The buttons are named
  `action`, so `form.action` resolved to a `RadioNodeList` and the board received
  `POST /board/discovery/[object RadioNodeList]`; the card's script now reads a server-rendered
  `data-action` attribute and the plain form action stays the no-JS fallback. A board request whose
  path carries `[object ` is refused with a 400 naming the button that sent it.
- One answer to "is an update pending". `deploy.update_pending()` is the comparison `deploy check`
  already made, now also used by `deploy update` (which no longer refuses while `origin/main` is
  ahead of the recorded head just because the hourly marker is absent; `--dry-run` prints the
  deployed/main pair), by `GET /api/status`'s new `update_pending` key, by the health banner, the web
  badge and the queue viewer. The remote tip is cached in `<state_dir>/deploy-remote-main.json`, so
  the request path reads the cache and never shells out to git; a failed lookup returns
  `pending: false, source: "none"` with a reason and a 15 s bound instead of raising. The marker is
  a secondary hint only when the revision comparison cannot run.
- A blocked merge job no longer starves the queue once its PR is healthy. A job blocked by the
  merge worker's arm window ("was not merged within 30 minutes of queue-arming") with no repair
  card and a live PR that is `CLEAN`/`BEHIND`, `MERGEABLE` and green classifies as `queue`
  (`stale_merge_block`) so the fill re-arms it; a repair card holds the branch only while its turn
  is running, so a merely queued card no longer keeps a clean PR out of the queue
  (`repair_not_running`). The arm window itself no longer blocks a queue-mode arm: at the
  configured depth the queue's drain exceeds 30 minutes and the block was not repairable, so the
  timeout now applies to auto-mode arms only.
- A grouped re-pin owner that carries `{"pin", "members"}` and no owner measures itself:
  `perf.run_perf_stage` and `repin.evidence` dispatch on `repin.is_linked` instead of a non-empty
  group block, so an owner card boots its own ABBA pair and its ship gate records that receipt
  rather than refusing with `link_pin_mismatch` against an empty owner id. The corrected reader
  takes effect at the next daemon start.
- Health no longer counts queued `discovery` holding-stage cards as starved or as waiting for
  capacity: the stage is never dispatched, so those items are listed separately as not yet admitted
  (`not_yet_admitted_items`, `queue.not_yet_admitted_depth`, and the `/api/status` health count).
  A discovery-only queue therefore no longer marks the board unhealthy, while a stalled admitted
  item still does.
- An unknown `decision_classes` key no longer rejects the whole `gate-autonomy.json`: the known keys
  apply, the unknown one is kept verbatim (a toggle here never drops it), warned once at warn level,
  and surfaced as `ignored_keys` on `GET /api/gates/autonomy`, the Approval Inbox panel and
  `autofactory autonomy` ("this build does not know it — upgrade the daemon"). A known key with a
  non-boolean value still rejects the document wholesale. This is the incident it prevents: between
  03:03 and the 05:23 deploy the operator's `repin: true` sat in a file read by a daemon that
  predated the class, and the loader silently kept its last good policy.
- The queue viewer keeps the reader's place across a refresh. A log tail appends in place while the
  view sits anywhere but the end (one `f` press re-follows from the end), and a cap key re-renders
  the limits table in place instead of dropping the cursor to the first row and aiming the next
  adjust at the wrong cap.
- The deploy command pauses as `autofactory-deploy` and resumes only that pause. A drain no longer
  impersonates `operator`, so the daemon's human-only resume guard no longer refuses the deploy's own
  activation; a pause a human set (`operator`/`tui`) still needs the human, and a factory already
  paused when the deploy starts is left paused with its actor and reason untouched. A pause the
  deploy itself left behind when an earlier window aborted (actor `autofactory-deploy`, reason
  starting `autofactory-deploy: drain before restart`) is its own state: the next successful window
  logs it and resumes the scheduler instead of leaving the factory paused forever, including when
  that window finds the new head already deployed.
- Discovery checks the tracked tree before proposing: every candidate is matched against
  `recipes/**` and `attic/**` by org-stripped model repo, served model name, normalized model family
  (size, quant, runtime, and route tokens ignored), and an exact repo+revision pair. A shipped match
  is suppressed unless the run names a genuinely new quant, route, or size in `why_not_duplicate`,
  and the card then names the shipped recipe (`spec.existing_recipe`) with that line; an
  archived-only match is rejected as `deprecated_attic` with the attic path. The live Picom
  ds4 candidate that duplicated the shipped Picom TP4 1M arm was rejected on this evidence.
- Discovery runs a deterministic screen before a candidate reaches the queue: each candidate gets
  one reason code in `screen_report` (`already_published`, `in_pipeline`, `ring_topology`,
  `exceeds_tp6`, `superseded_by`, `deprecated_attic`) and a rejected candidate writes no item. The
  tensor-parallel limit is computed in one place from the fleet's own numbers (121.69 GiB usable per
  node, 0.5 byte/param, 1.15 runtime overhead, a six-node cap), and an exact published match can no
  longer be overridden by `why_not_duplicate`.
- Discovery accepts a runtime candidate with an empty `model_repo` when it carries a http(s)
  `source_urls` entry, and keys both batch and cross-sweep deduplication on the first such URL so a
  runtime is not re-landed every hour. A discovery failure classed `schema_error` is recorded
  `failed` and waits the task interval instead of burning the 60 s retry backoff; transient
  failures keep the bounded backoff.
- The `gc-sweep` task records `failed`, naming the leg and its error, when any sweep leg throws:
  per-leg verdicts ride in the report's `legs` block, counts still report in `last_detail`, and a
  sweep that merely refused to delete something stays `ok` (the refusal is the safe outcome).
- A support authoring payload's empty `members` list names no batch member, exactly like an absent
  key. The authoring template always shows `members`, so a non-batch turn that echoed it as `[]`
  was rejected after its edits were already made, costing the stage every attempt; a non-list, more
  than eight entries and a repeated PR number still fail, and a repair batch still requires one
  outcome per member.
- `repin reconcile` no longer applies the re-pin `no_trigger` policy to a delegated support card.
  Those cards inherit `kind: repin` from the card that opened their gate and carry `spec.delegation`
  with no re-pin block, so the policy retired each one within a tick of creation, before any support
  turn could run and while the card that proposes the pin kept its own verdict. A card without a
  delegation block still retires on `no_trigger`, and a delegated card that overruns its declared
  budget still retires on `budget_exceeded`.
- A no-op watch self-repair no longer records `watch.repair_applied` on every pass.
  `gates.self_repair_item` now returns whether it changed the item, and `self_repair_failure`
  refuses without recording when every affected technical gate already waits on a live delegated
  support child.

### Added

- A daily `recipe-updates` census. `tools/recipe-updates.py` imports the refresh sweep
  in-process and adds six checks the sweep does not do (newer quantisations of a model whose arm
  has a measured receipt, canonical/archived upstreams, recipe-lint drift against a
  `(path, code, line)` baseline and receipt staleness against a newer upstream signal), with
  `coverage: ran|unavailable|skipped` per check and exit 2 when any check could not run.
  `pipeline/updates.py` runs it into `<state_dir>/updates/<run_id>/`, spends one bounded
  `updates` stage turn ($0.50/600 s, `read` + `web_search`) on the top fifteen findings, and
  lands every finding (and every decline, with its reason) as a Discovery card carrying
  `spec.updates`; landing skips an open key, an attic filename, an already-observed pin and a
  tracked quant child. The `recipe-updates` handler is seeded on the existing scheduled-task
  machinery at 86400 s with a 3600 s timeout and due at startup, so its own claim prevents
  overlap; a census that exits 2 fails the row with no agent turn, and `last_detail` carries
  the counts and cost.
- Every card carries a budget handle: a line with the item's current allowed hours and dollars and
  a "Set budget" form prefilled from that pair on Work DAG nodes (a Set budget button opens the
  item card), approval cards, Technical Support, Pull Requests and Shipped cards (terminal items
  get no handle). The form posts the card's `spec.budget.allowed_h`/`allowed_usd` ceiling through
  the existing `POST /api/items/{id}/budget`, and the card's figures and money bar show the new
  ceiling after the save.
- Board and database garbage collection (`gc.py`, `gc-sweep` scheduled task). Terminal cards are
  **dismissed** — one `items.dismissed_at` timestamp (schema 15), filtered in `list_items`/
  `list_shipped` so every board surface drops them at once, reversible through
  `POST /api/items/{id}/undismiss`; each dismissal carries its rule, basis timestamp and window in
  `gc.item_dismissed`. Receipts are **deleted two-phase**: the sweep appends one frozen line per
  retired receipt (id, item, run, date, verdict, key numbers) to `attic/<lane>/RECEIPTS.md` in one
  isolated-clone PR, and only after that PR merges does it `git fetch` the base, verify every stored
  line and sha256 from `FETCH_HEAD`, delete the rows in one transaction and unlink the artifact
  directories inside the receipts root. Any failure before the byte check writes `gc.refused` and
  deletes nothing. Guards: citation by any tracked file outside the digests, a still-shipped arm's
  recipe in the tree, an unfinished stage run, a live log inside the directory, an escaping
  `receipt_dir`. New `[gc]` config (fail-closed), `GET /api/gc/state`, `POST /api/gc/sweep`,
  `autofactory gc status|run [--dry-run]`, and a full report at `<state_dir>/logs/gc/`.
- Resolver cases now close as `resolved`/`anomaly_cleared` when their trigger no
  longer holds (the tier-3 gate was approved or the item retired elsewhere), and
  a turn that hits its turn allowance gets one tool-free finish turn to emit the
  JSON answer; the killed turn's usage cost is recorded from its transcript.

- The Approval Inbox signposts awaiting work filed on another page: when any awaiting item is
  bucketed as technical, a line links Technical Support with that count; when one waits on a state
  repair, a line links the repair section. Both counts come from the same buckets that fill the
  sections and the tab counts, and each line disappears at zero.
- An iterating resolver for hard anomalies (`resolver.py`). Four daemon-computed triggers (a tier-3
  technical gate, a stuck working item, one repeated failure signature, one defect class failing
  several items) open one support-track case item; a resolver turn pre-commits a diagnosis, a bounded
  unified diff and recorded verification, and a fresh reviewer on a separately configured
  `resolver_review` model votes with a fixed rubric. A disagreement, insufficient evidence, an apply
  failure or a tampered patch starts another iteration with a 1.5x larger turn allowance (20, 30,
  45, ... capped at 200). Money and time are fixed per turn at 5.00 USD and 4 h; the prompt and case
  input carry those ceilings plus the remaining turns, and the runner enforces the allowance from
  `turn_end` events (omp has no turn cap, so the countdown is a prompt-level approximation). Only a
  turn exhausting its own 5 USD or 4 h ceiling opens the tier-3 card with the full iteration history. An agreeing review opens a `structural_change` owner gate (a new decision class, default
  off); `gate_decision` refuses to auto-apply without an agreeing review from a differently configured
  model, `AutonomyStore.update_class` refuses to enable the class without that model, and the apply
  path goes through the normal branch -> PR -> merge lane with a sha re-check, `git apply --check`,
  verification exit-code match and deploy-gated closure. New `[resolver]` budgets, an
  `omp.stages.resolver`/`omp.stages.resolver_review` pair, a live `"resolver"` kill switch in
  `gate-autonomy.json`/`POST /api/gates/autonomy`, and board cards for the case record.
- A money-budget bar on every card whose item is budgeted in dollars: the shared card model renders
  spent of allowed, remaining and a status word ("Within budget", "At the limit", "Over budget" with
  the overage named), with the numbers always beside the colour and the same bar geometry as the
  stage and time bars. The envelope is the card's own item budget (`budget_usd` from
  `estimates.item_totals`, carried in the gate payload); a card without an envelope renders no bar.
  Approval, item and support cards use it.

- Per-card item budgets and overage gates: every card carries
  `spec.budget.allowed_h`/`allowed_usd`, written at creation from an explicit spec pair, else the
  Budget tab's `item_default_budget` in `spend-budget.json`, else `[budget] item_allowed_h`/
  `item_allowed_usd` (default 12 h / $3). An explicit pair is the authoritative ceiling even below
  the derived track base ($5.25 production, $3.75 support), extensions add to it, and measured time
  is real elapsed time (never capped per stage). `POST /api/items/<id>/budget` edits one card with
  an `item.budget_set` audit; `autofactory budget backfill` is the idempotent one-off for existing
  cards (prior pair and replaced extensions recorded in `spec.budget.history`). On each stage
  transition `runtime._settle` opens one deduped owner `failure_triage` gate only for a genuine
  overage (`origin=item_budget`), carrying measured vs allowed money and time, the overage, the
  waiting turn and the bounded extension approving grants; `spec.budget.answered` suppresses a
  repeat, approval writes the extension (`item.budget_extended`) and rejection
  (`item.budget_declined`) retires or parks via the normal rejection transition. The autonomy
  resolver never approves it.
- An hourly `discovery` scheduled task (3600 s interval, 1800 s timeout, enabled, due at startup)
  runs the runtime's forced Discovery sweep synchronously, so its claim spans the sweep and a second
  pass is skipped. A failed or budget-skipped sweep records its reason and is rescheduled; the task
  is the sole Discovery driver, and `scheduler.discovery_interval_s` is accepted but no longer
  consulted.
- Scheduled tasks (`scheduled_tasks` table, `scheduled.py`): named in-code handlers, interval
  cadence, atomic claim with live-process protection and dead-claim recovery at startup, one worker
  with a per-task timeout, retry backoff capped at the interval, coalesced missed runs, and
  `scheduled_task.*` / `deploy.*` events protected from pruning. Scheduled work is not gated on
  `scheduler.paused`. `GET /api/scheduled-tasks`, `POST /api/scheduled-tasks/run` and
  `POST /api/scheduled-tasks/update` expose the rows; the Scheduled tab shows one card per task with
  a worded outcome and Run now / Disable-Enable.

- Deploy-pending fence and its first scheduled task. `autofactory-deploy --apply` records the
  activated head in `<state_dir>/deploy-state.json` and clears `<state_dir>/deploy-pending.json`.
  The daemon's seeded hourly `deploy-check` task compares its pinned `code_identity()` with
  `git ls-remote origin refs/heads/main` and the serving worktree: a dirty worktree or a head that
  is not the branch tip raises the marker (`behind`); an unreachable origin or unknown worktree
  finishes `unknown` and changes nothing; matching heads clear it only on evidence that changed
  since the raise. The scheduler reads only the marker, refuses stage, support and merge dispatch
  with the stable reason `deploy_pending` while still resolving owner gates, never counts the wait
  as starvation, and fails closed with the error named when the marker is malformed. Health and
  `/api/status` carry `deploy`; the board shows `update pending: deployed X is not origin/main Y`.
  The manual `autofactory deploy check` command remains (exit 0 up to date, 1 pending, 2 cannot
  prove); the hourly systemd timer it used is gone.

- Operator spend budget: `stage_runs` now records the omp `model` and `provider` it ran with
  (schema v13 adds the columns and a `started_at` index), and the new `spend.py` reads measured
  spend per half-open UTC daily/weekly/monthly window from recorded stage-run cost plus priced
  node-hours, showing approved owner gates' declared cost beside it (never added). The settings
  document `<state_dir>/spend-budget.json` carries the window, `total_usd` (null = no budget),
  `{warn_pct, pause_pct, stop_pct}` thresholds (null disables a tier), the
  `pause_classes` a pause suppresses (`spend`, `model_download`, `container_build`,
  `external_access`, `credentials`), per-scope limits and an optional `node_hour_usd`; a missing
  file or null total changes nothing, and a malformed or unknown-version file keeps the last good
  document and refuses writes. `GET /api/spend` reports the live state and graph;
  `POST /api/spend/budget` validates, writes and audits before/after as `spend.budget_updated`;
  `POST /api/spend/backfill` (and `autofactory spend backfill [--since]`) is the explicit,
  idempotent transcript backfill for model/provider and never runs automatically. The budget
  composes with gate autonomy as a second suppress layer: pause keeps the configured classes'
  owner gates pending with one stable `gate.auto_resolve_skipped` reason, a `class:<c>` limit keeps
  a gate pending when its declared cost would cross the limit, and a hard stop refuses new
  dispatch as `at_spend_budget` while merge/repair lanes and running work continue; scheduled
  discovery skips once per window (`discovery.scheduled_skipped`) while operator-triggered
  discovery still runs, and health reports queued work as `spend_budget_reached`, never starved.
  The board shows a plain-value band (inline SVG: solid spend, dashed budget, dotted projection)
  on every page and a Budget page with the graph, settings form, scope limits and the shared
  decision-class panel. Discovery turns have no stage-run row and therefore no measured spend in
  the budget; only stage turns are attributed.

- Per-decision-class autonomy: every owner gate derives one stable class from its `boundary`,
  `decision_kind` and requested kind (`post_fit`, `model_download`, `spend`, `container_build`,
  `ship_or_retire`, `external_access`, `credentials`, `licence`, `ambiguity`), and each class carries
  its own persisted switch in `gate-autonomy.json` (`decision_classes`), a risk note and a default.
  Routine classes default on to preserve today's policy; external access, credentials and licenses
  default off until the operator opts in; `container_build` defaults on but stays manual until the
  acquirer can run builds; `ambiguity` cannot be enabled. A gate resolves only when its class switch
  and its gate type's switch are both on, read live each tick. `GET/POST /api/gates/autonomy`
  carries `decision_classes`/`decision_class`; the Inbox and the TUI (`a`) group the switches by risk
  with the current value and what each enables.

- Executable container builds (`autofactory/containerbuild.py`): an approved `kind: build`
  requirement or a fit-marked `needs_container_build` item now leases exactly one free GB10 node
  (no active lease, fence, running container or unprobeable host), uploads the item's branch
  checkout, and runs the repo's documented `docker build --platform linux/arm64` line; it captures
  the pushed digest, pins the recipe's `container:` line on the branch, and records a receipt whose
  `serve_logs` carries the build log. Before building it reads the registry anonymously
  (`ghcr.io` pull token, `tags/list`, manifest `HEAD`) and reuses a tag the recipe already names.
  After pushing a new package it makes the package public and proves the image is anonymously
  pullable (empty `DOCKER_CONFIG` manifest inspect); when GitHub refuses the visibility change and
  the package is not public it fails with the exact missing scopes (`write:packages`, and
  `read:packages` for the org package list) instead of an opaque 404. The org package list's 403 is
  named in the discovery note; discovery falls back to the packages the repo references.
- An `asset_acquisition` gate carrying a container build now auto-approves under the asset switch
  (builds are executable). External access, credentials and licenses stay owner-held: a gate whose
  requirement kind is `access`/`credential`/`licence`, or whose `boundary` says so, stays pending.
- The support authoring contract accepts `kind: build` requirements that name `package`,
  `dockerfile`, `tag` and `recipe_path` (optional `build_args`, `context`, `min_free_gb`); the
  support stage executes every approved build once, before the turn, from the item's own workspace.
- The verifying stage input carries a `pr` record (`state`, `head_sha`, `merged`, `check_verdict`)
  read once from the linked PR (repair card, top-level URL, or support artifact). `repair_effectiveness`
  consumes that record instead of probing GitHub a second time, and fails closed when the record is
  absent instead of passing on a guess.

- Per-type owner-gate autonomy: a `policy` resolver runs at startup and before every scheduler tick
  and resolves routine owner gates with the same DB transitions a manual decision uses — approving
  `post_fit`, `license_unlock`, owner-stamped `asset_acquisition`, an owner-boundary
  `failure_triage` that carries an explicit `on_approval` action, and a `ship_or_retire` only when
  its own recommendation is ship/retire. Each type has a live switch in
  `<state_dir>/gate-autonomy.json` (atomic, re-read every tick, seeded by the new
  `[gates.auto_approve]` config defaults; a malformed file keeps the last good policy and surfaces
  `file_error`), read and flipped through `GET`/`POST /api/gates/autonomy` with
  `gate.autonomy_updated` / `gate.auto_resolved` / one-shot `gate.auto_resolve_skipped` audit events.
  A switched-off type, a `retest`/absent ship recommendation and a boundary triage with no action stay
  pending; technical/delegated gates, `unknown_exception`, deferred owner gates and discovery
  candidates are never touched, so Discovery accept/reject remains the operator's routine decision.
- The Approval Inbox carries a compact Gate autonomy panel: one switch per owner gate type
  (`post_fit`, `license_unlock`, `asset_acquisition`, `ship_or_retire`, `failure_triage`) showing
  "on — resolves automatically as a policy decision" or "off — waits for you", with a CSRF toggle
  that flips the live store in the daemon's own process (`POST /board/gates/autonomy/`, audited as
  `gate.autonomy_updated`) instead of an HTTP round trip. A sixth row carries the merge-lane switch
  (`pr_merge`): on means eligible factory PRs queue themselves for merge, off means PRs wait for the
  manual Merge click. A malformed policy file is surfaced inline
  while the last good switches stay visible, an unknown type or non-boolean is refused with the
  reason inline, and the panel notes that discovery candidates are always the operator's decision.
- GitHub can own the merge wait when the base branch's rules make it authoritative: after the
  local gate and push the merge probes the branch rules (`gh api repos/{slug}/rules/branches/{base}`)
  and arms a required merge queue with `gh pr merge --merge --match-head-commit <sha>` (no
  `--auto`) or a required `gate` check with `--auto --merge --match-head-commit`; `spec.merge`
  records `state: armed` with the mode, owner, armed head and time, and the job polls once a minute
  instead of holding the merge lock for the wait. The poll finishes on merged, blocks on closed,
  and stops the arm (`--disable-auto`, best-effort) and falls back to the synchronous path on a
  moved head, a dropped auto-merge request, a dirty/draft PR (or behind, auto mode only — a queue
  entry is expected to be behind) or thirty minutes without a merge (tooling block, no card). No
  required check, a probe error, a refused arm or a second auto-mode arm keeps today's path; a PR
  armed elsewhere blocks and is never adopted; retiring an armed job stops its arm; the board shows
  an armed badge with the merge button disabled; `gate.yml` gains `merge_group:` so the queue's
  combined-tree branches run the same gate.
- A no-rebase fast path for PRs GitHub already reports mergeable with green checks whose changed
  files are disjoint from what moved on the base since the merge base: neither side may touch a
  coupled path (`mods/`, `tools/`, `tests/`, `autofactory/`, `.github/`, root files), the local
  gate runs on the tree that will land (a local no-ff merge of the head with the current base),
  the PR is re-read immediately before the merge, and `gh pr merge --merge --match-head-commit`
  pins the gated head. Any guard failure falls back to the existing rebase path unchanged, and a
  merge refusal is a tooling verdict with no repair card.
- A merge-repair lane: a maintenance item carrying the merge code's `spec.merge_fix` block runs
  under the top-level `merge_repair` live lever (`scheduler-limits.json`, default 1, skip reason
  `at_repair_limit`), exempt from the support track and stage caps but still bounded by
  `max_parallel_runs`, ranked after merges and before production, with a repair count, a
  `merge_repair` zero-cap entry, and CLI/TUI surfaces (`--set merge_repair=N`, a 13-row caps table).
- A local-gate pass cache (`gate_pass_cache`, schema 11) keyed by the post-rebase tree, the base
  commit and a gate version (epoch plus a digest of the gate commands): only passes are stored, a
  red gate always re-runs, and a retried merge job whose inputs match records a cached-pass step
  and skips the 77-89 s gate; rows are pruned to 200 on write.
- An operator-curated Discovery lead list at `<state_dir>/discovery-sources.json`: up to 50 URLs and
  search terms, validated (absolute http(s) URLs up to 500 characters, 1-200 character queries),
  deduplicated case-insensitively, written atomically, and audited as `discovery.sources_updated`.
  `GET/POST/DELETE /api/discovery/sources` and a Sources to mine panel on the Discovery tab add and
  remove leads; every sweep carries them as a `sources {urls, queries}` block in the stage input and
  the prompt reads each URL and runs each query within the 12-tool budget before looking elsewhere.
  A malformed file is surfaced, never overwritten, and fails the sweep before any `omp` turn; an
  empty list leaves the stage input unchanged.

### Fixed

- A refused prefill rate no longer invalidates a chat throughput cell: the receipt validator
  treats `pp_ts_mean` as opportunistic, keeps the refusal in `pp_reason`, and decides cell
  validity from decode measurability plus a positive `tg_ts_mean` and sample count. The picom
  ds4 DeepSeek-V4.1-Flash recipe now declares `defaults.max_num_seqs: 16` to match its
  `--slots 16` grant, so the 2048-token ladder's pp bound scales by the real slot count.
  The benchmark meta parser reads that default as the perf slot cap; the engine's grant
  stays in the recipe env, so the custom launcher needs no matching command flag.

- Pre-production dropped every completed turn as stale after an asset acquisition: the
  download/container-build acquirer bumps `item.version` through `db.update_item`, and the stage
  transitioned with the pre-acquisition version, raising a `ConflictError` that `_run_guarded`
  discarded, so the item never left `pre_production`. The stage now re-reads the item after
  acquisition, so the transition succeeds and `next_spec` carries the acquirer's recorded build
  instead of clobbering it.

- The scheduled deploy-check is due on every daemon start, so `last_detail` reports a run under
  the build that is actually deployed instead of keeping a pre-deploy verdict, with its old heads,
  until the next hourly slot. Every detail names the run it came from, and the in-sync detail now
  records the origin head it compared beside the deployed one; a recorded run's heads are never
  rewritten.
- Every item in `awaiting_approval` now lands on exactly one board page. The Approval Inbox keeps
  "Waiting on you" (an actionable owner decision), "Being handled by the factory" (deferred or
  delegated owner work with a live support task) and a "needs repair" section for items left with
  no open gate; Technical Support carries the technical work, tier-3 escalations included. A
  pending card whose support item was retired no longer renders as an owner decision, the Inbox
  tier-3 section is gone, and the nav counts are computed from those same lists.
- Support escalations and asset cards were classified by their cost label, not their work: a
  support turn that listed a workflow build/push and a head-side `hf download` opened a
  `failure_triage` card stamped `boundary=spend` and asked the generic "Approve the spend this work
  needs?", forcing the owner to answer asset acquisition; the same happened to a failed-boot retry.
  Every creation path (`_gate_for_escalation`, `_escalate_delegation`, `db.escalate_gate`, the
  support `requires` block, `ask_owner`, preprod's asset gate) now derives the gate type,
  `decision_kind` and owner `boundary` from the requirement kinds via
  `gates.requirement_decision`: download/build is `asset_acquisition`, verify/retry is
  `failure_triage`, and only a set with no concrete kind (an unpriced money commitment) is a
  `spend` boundary; a cost label beside concrete kinds never widens them to spend. Requirement
  lists are stored on the gate (`requirements`/`items`) and the card's ask and why name each
  concrete step (repo@revision, image tag, stage to retry) instead of the generic spend sentence.
  The decision-class registry gains `failure_triage` (default on); a genuine owner spend answer is
  still never auto-approved.

- A failed asset acquisition (a renamed, private or absent Hub repo) escaped pre-production as an
  unhandled `AssetAcquisitionError`, and its traceback became the triage evidence. The stage now
  returns a clean `asset_acquisition_failed` result naming the repo id, revision and the
  `hf download` line, plus the rename/private/absent hint, so triage names the cause. Declared
  mods are now resolved as the directories recipes reference (`mods/<name>`): every file under
  one is hygiene- and syntax-checked, an absent or empty directory is the `missing-mod-file`
  guard, and a payload entry the recipe never references fails as `[mod-not-referenced]`
  instead of a phantom missing file.

- Pausing the scheduler fenced only the tick: a dispatch the tick had admitted before the pause
  still started its stage run from the pool (observed 62 s after a 19:17Z pause), so a paused
  factory could begin new work. Every stage entry now re-checks admission — `_dispatch_one`
  refuses mid-tick, each pooled handler refuses before creating a stage run, and the refusal is
  recorded as `dispatch.refused_paused` and the item requeued; in-flight runs are untouched. A
  pause also no longer freezes owner-gate resolution: the resolver runs before the paused
  early-return with the same decision table (it cannot resolve anything a resumed tick would
  refuse, transitions no queued item and dispatches nothing), while the merge/repair queueing
  pass stays behind the pause.

- The scheduler recorded `operator` for every pause/resume whose caller omitted an actor, so a
  worker's `./bin/autofactory scheduler resume` looked like the operator's. The API now defaults an
  omitted actor to `unknown` and records the request `source` (`api`/`cli`/`tui`/`web`), the CLI
  sends `actor=cli` by default with `--actor` to override, responses carry `changed` and the current
  state, and a non-human actor cannot lift a pause: it is refused (`scheduler.resume_refused`)
  naming the pause and the explicit human override.

- Stage children inherited the operator's own `bashInterceptor` from `~/.omp/agent/config.yml`, so
  the read/grep calls the stage prompts teach were refused. The runner now passes a stage-local
  `--config` overlay that disables the interceptor for that child only and leaves the rest of the
  operator config inherited.

- Factory PRs piled up with a blocked or missing merge job while the lane waited for the owning
  item to reach `done`, a state the item could not reach until its own PR merged
  (`spec.support.deploy_required`). The scheduler's `pr_merge` pass is now a lifecycle
  reconciler over every open PR: it links a PR to its owner by recorded URL, support artifact,
  branch or body marker, and computes readiness from content state (owner done, inclusion
  retirement, or live head equal to the authored and validated commit while no support turn is
  authoring and no newer attempt of the same work exists). It reconciles jobs/repair cards whose
  PR closed or merged, retires and never dispatches a repair card for a closed/merged PR, gives a
  dirty blocked job its rebase card before GitHub calls it mergeable, prefers clean PRs for the
  lane slots, and closes an open PR only with evidence that its head already landed. Skips remain
  fail-closed; ambiguous or unknown owners wait. `autofactory pr reconcile` prints the read-only
  queue/repair/close/wait plan and `--apply` executes it.

- Gate autonomy could fabricate an owner's spend answer, so the same question came back:
  `picom-census-end-early` carried twelve owner gates in two days, three of them `failure_triage`
  spend gates resolved as `policy` within thirty minutes, each executing nothing before the
  support turn re-authored the same card. A `failure_triage` owner gate whose
  `decision_kind`/`boundary` names spend, external access or credentials now stays pending with
  one recorded `gate.auto_resolve_skipped`, and the register import is pinned one-shot by row id:
  a retired row is never re-created or reopened by a later import.

- Rejecting a gate in the Approval Inbox could retire the whole item even when another
  gate or blocker still held it. A rejection now retires only the item's last blocker;
  otherwise the gate closes and the item stays live. The Inbox names the consequence on
  the card and asks for an explicit confirm ("Rejecting this gate retires the item for
  good. Continue?") exactly when the reject would retire.

- A lease outlived the work it reserved: placement reads every unreleased row as held, but only
  startup reconciling ever reaped one, so a crash that kept its lease (perf's fail-closed
  teardown path) pinned its nodes until the daemon restarted — the fleet reported
  `active_leases: 0` while dispatches deferred with "insufficient free nodes". A hold now ends at
  the earlier of its TTL and its item leaving the dispatch queue (`list_reapable_leases`), the
  unlaunched reservation is released on the next scheduler tick, and the verified
  `reap_and_expire_stale_leases` sweep runs every five minutes from stall supervision instead of
  only at startup, still releasing only after proving a clean reap on every node.

- The performance stage's chat throughput ladder ran behind an 1800 s SSH ceiling, which killed a
  valid 4-rung x 5-run run whose arm streams its PLE table from disk (C1+C2 took ~27 minutes), left
  `throughput.cells` empty and collided in-flight requests with the quality suite. The ladder now
  defaults to a 4800 s budget, the perf stage passes it explicitly, and both stay under the 7200 s
  lease TTL; the ladder and its runs are unchanged.

- The throughput parser compared a rung's aggregate pre-fill rate against a bound derived from one
  request's first content token, so a vLLM serve whose `max_num_seqs` sits below the rung failed on
  arithmetic alone (the Nemotron 3.5 Super VL c10 row: 794.84 tok/s aggregate over 2 slots against a
  617.96 bound, refused at 5x). `RecipeMeta` now parses `defaults.max_num_seqs`, the perf stage
  passes it as `slot_cap`, and the pre-generation pp guard divides the aggregate by
  `max(1, min(concurrency, slot_cap))` before applying `PP_PREGEN_TOLERANCE`; the recorded
  `pp_ts_mean` stays aggregate and each cell carries `slot_cap`. A serve that declares no grant
  holds one slot, so the FLUNG c1/c10 refusals are unchanged, and `check_slot_grant` still reads
  only `defaults.parallel`: a vLLM slot cap is footnoted, never a launch refusal.

- The item detail link dumped a raw JSON document into the browser. A browser now gets
  the item's plain-language card plus its gate cards at `/board/items/<id>/detail/`,
  while the live drawer's `Accept: application/json` request keeps the same JSON payload.

- A dormant `support_dispatch=false` switch could silently disable the Merge button: the support
  track is now always ranked (only merge jobs stay eligible when the switch is off) and the runtime
  always registers the backlog support handler, while a missing one still surfaces as a
  missing-handler error.

- The Merge button's job could never run: `merge.py` asked `gh pr view --json` for
  `baseRepository`/`baseRepositoryOwner`, which the installed gh rejects (`Unknown JSON field`), so
  every merge blocked at step 1 and each created a technical item. The view asks only for real
  fields and derives the base repository from the PR url; a second merge request for a blocked PR
  re-queues that same job (the board's Retry merge button), and a tooling failure now blocks
  without creating an agent item.

- A merge read the PR's head once and treated our own force-push as somebody else's edit: GitHub's
  PR record lags a push by seconds, so `fix_item_id` cards were spawned for PRs whose checks were
  in fact green. The merge now polls the reported head (five-second interval, two-minute bound)
  until it matches the pushed sha before trusting any check; a record that never catches up
  blocks as a tooling verdict naming both shas, with no repair card.

- A merge job no longer rebases a branch underneath a repair card that is still working on it:
  while a `merge_fix` card for the PR is queued or running, or parked in backlog/researching/
  authoring/verifying, the merge requeues itself with a five-minute backoff and touches nothing.

- A blocked technical support gate was listed under "Waiting on the agent" with a card claiming
  the factory was handling it, though a blocked handling record means no agent turn is running or
  claimed: it now lands in the Blocked section, its card takes the blocked tone and says nothing
  is handling it, with the same clear-the-block ask as the item-side blocked card. Escalated and
  tier-3 gates keep their sections.

- A branch with changed files and no pull request said it was "waiting on automation to open the
  PR", though no automation opens one: the row now says no PR exists, the branch is not merged,
  and it needs a PR or the item must be retired.

- A triage or stage pass created for one stage run could transition or interrupt a newer run the
  item had moved to: an operator stop plus a re-dispatch during a triage turn ended with a
  `failure_triage` gate on the healthy new run and a supervisor sweep that closed its cell as
  `item_left_running`. Every triage escalation and action, every support turn (paused, boot,
  payload apply), and every perf result now carries its originating stage-run id and fails closed
  — `item.turn_superseded` plus a `superseded` result — when the item's latest stage run differs.
- Pre-production trusted a fit turn's `needs_download=false` as proof the pinned checkpoint was
  resident, so a moved revision whose blobs were already cached but whose snapshot directory was
  never materialized skipped acquisition and failed later in performance assessment. Pre-prod now
  probes `models--<repo>/snapshots/<revision>` on the head and opens asset acquisition (or
  downloads) when the directory is absent or the probe is unreadable; an approved
  `failure_triage` on a performance-assessment item re-enters pre-production on the documented
  re-author edge instead of re-queuing the same stage.

- A merge-repair card whose PR had already closed or merged spent a whole verifying turn and then
  failed `inconclusive`: the effectiveness guard answered `repair_pr_not_open`, which the runtime
  recorded as a capability failure. The verifying turn now resolves the PR first — a closed or
  merged PR retires the card as superseded (recording the merged PR that replaced it, e.g.
  `superseded_by_pr: 72`) with no omp turn — and a PR that closes mid-turn is re-probed before
  `repair_effectiveness`, so it is never asked about a non-open PR.

- The throughput pre-generation guard compared llama-benchy's aggregate `pp_throughput` to a
  single-request bound, so every healthy ladder above c4 was refused by a factor of its
  concurrency (Qwen4 c5 81.46 tok/s against 17.94, c10 77.37 against 9.20). The bound is now the
  aggregate `concurrency * prompt / e2e_ttft`; the 4x tolerance and the physical roof are unchanged.

### Changed

- The Budget page's `ambiguity` class reads as "Not auto-approvable" and lists the live cards it
  holds (three titles, then a count, or a one-line empty state) in place of a switchless row
  described as "nothing yet"; the key and the class semantics are unchanged.
- A pending decision now opens with the decision itself, in both the Approval Inbox and the TUI item
  view: what the gate releases (the item and the exact step), why a human is needed (the
  spend/build, access, credentials or license boundary, or the recorded autonomy skip reason), what
  approving runs and what it costs, the risk of approving, the consequence of declining, the expiry
  (none today: the gate waits), and one link to the item. Ids, field tables, history and the raw
  payload move behind one collapsed "Full context, records and payload" disclosure; approve/reject
  semantics and the reject-retires warning are unchanged. `GET /api/gates` and the item-detail gate
  rows now carry `auto_resolve_skipped` (the recorded reason the autonomy pass left the gate).

- Dispatch now applies the operator's `largest_fit_first` rule: among eligible candidates that fit
  the current free unfenced/unleased nodes, the largest `node_cost` runs first so a multi-node
  reservation is placed while its nodes are together. A candidate that does not fit is skipped,
  never partially placed, and smaller work proceeds; equal reservations keep the server rank
  (lane, tier, weight, queue age, id), and merge jobs/repair cards reserve no nodes so they keep
  their prefix. An item queued past `queue_starve_s` (default 900 s) is boosted ahead of larger
  non-starved work so a stream of large reservations cannot pin it. Caps, fences and leases are
  unchanged; `queue_starve_s` is now also passed to the scheduler.

- The merge lock now survives crashes without wedging the lane (schema 12 adds
  `merge_lock.holder_proc`, a `pid:boot_id:starttime` signature with an in-place migration for
  old four-column tables): a dead recorded process is taken over even before its expiry, an
  empty legacy row is taken over only after its TTL, a live process is never displaced, the
  liveness read and the upsert share one transaction so racers serialize, startup clears a dead
  or empty row, and the holder query agrees with acquisition. The TTL drops to ten minutes and a
  heartbeat renews it once a minute for as long as a merge holds a locked scope —
  a failed start aborts the merge rather than run unprotected — while a platform without a
  readable signature keeps a two-hour fallback lease above the gate and CI timeouts.
- Merge jobs run in a lane of their own: at most `scheduler.merge_lane_cap` (default 1, today's
  serial queue) merges are active, exempt from the support track, support stage caps and
  `max_parallel_runs`, ranked ahead of agent work. The DB-backed `merge_lock` is now taken in two
  scopes — PREPARE (resolve, clone, rebase, gate, push) and ADMIT (re-view, base check,
  `gh pr merge --match-head-commit`) — with the CI wait outside both, so a cap above one overlaps
  the waits while one prepare and one merge call stay in flight. A merge now lands only on the
  exact base the local gate tested: `spec.merge.gated_base` is recorded, a base that moves after
  the gate re-prepares (two attempts per round, three rounds, then a 60 s deferral), a busy prepare
  defers with a 10 s backoff, a busy admit polls the lock for up to 120 s, and admission refuses a
  base that no longer matches. The no-rebase fast path applies the same rule: it records the base
  its no-ff gate ran on, re-reads `origin/<base>` immediately before the merge call, and falls back
  to the rebase path (re-gating against the new tip) when it moved. A merge-fix item repairs the
  PR's own branch instead of opening a second PR.

### Added

- An optional console queue viewer (`autofactory tui`, new `tui` extra pinning
  `textual==8.2.8`): one grouped queue table (Needs you / Running / Queued / Held /
  Discovery hold) with item detail, a live stage-run log tail, and live scheduler caps.
  It needs an interactive terminal and only writes through pause/resume and the limits
  endpoint; every HTTP call runs off the UI thread and external strings are stripped of
  control characters before rendering.
- `[scheduler] pool_capacity` (default 64) sizes the worker pool and is the ceiling for
  live caps, replacing the hard-coded 32; a config below `max_parallel_runs` is refused
  and the limits report and response carry `pool_ceiling`.

- Board cards (Approval Inbox, Technical Support, Shipped, Work DAG nodes, and
  the item drawer) lead with a plain-English "What this is asking" sentence, a
  labelled detail block, and an honest stage-progress bar; raw JSON moved
  behind a collapsed "Technical details" disclosure, and every status carries a
  word plus a colour tone.

### Added

- Support `ask_owner` action: one owner card carrying the concrete question, why
  only the owner can decide (license, spend, or external access), options with
  cost and duration, and what the agent will do on approval. Routine work is
  refused as an owner ask.
- Bounded automatic retry for support turns: a schema or apply failure is retried
  twice with the exact error and prior payload injected into the next brief; a
  persistent failure opens a tier-3 technical card that carries the error
  verbatim instead of discarding it.
- Automatic multi-node reservation: a support item that needs more than one node
  leases free nodes at its boot, with fences, live claims, and memory-risky
  placement rules enforced by the lease manager; no owner card or approval stands
  between an eligible item and idle capacity. When no placement is free the item
  requeues with `insufficient_nodes`, and an expired unlaunched lease is released
  and re-created on the next boot.

- Tier-3 technical cards are a structured diagnosis (what failed, real attempts,
  what it needs) answered by retry-with-instruction, park, or retire; the old
  owner-verb form and its unreadable raw summary are gone.
- An over-cap support payload is shortened before validation instead of failing
  the schema: free text cuts at a sentence, then word, boundary with an
  `…[truncated]` marker, structured lists drop the excess entries, and a
  `payload_truncated` event records original/kept lengths on the run and item.
- A repo validation gate that fails only on a known mechanical guard (British
  spelling) has its deterministic correction applied in the files the turn
  authored, records `guard_autofix` with the file:line list, and re-runs the
  gate; remaining findings reach the retry brief as exact file:line/text lines.
- The run-log API (`/api/runs/{id}/log`) opens with a failure verdict — class,
  up to 10 bounded error lines, last command, exit code, and the last few
  event types/times — followed by bounded run events that carry the full log
  path. Inline run output over 16 KiB is replaced by a truncation marker
  naming its original size and log path, so one huge event cannot swamp it.
- Force-majeure terminations are interruptions, not attempts: a daemon restart
  (SIGTERM 143), host OOM, or pool outage is recorded under `interruptions`,
  leaves `retry_count` untouched, and requeues the item free at the same stage.
  Known-external preflight failures are free the same way.

### Changed

- Backlog turns can locate pins (`grep`/`find`), and the support prompts carry a
  routine pin/image-update playbook: find the pin, edit the recipe/Dockerfile,
  run `sparkrun recipe validate`, and request the lane boot proof.

### Fixed

- The watch ladder no longer kills a healthy boot in its pre-container window. Absence is death
  only for a run whose container was actually seen: a `found` scan or a heartbeat frame with the
  container up records the first sighting (`seen_at`, persisted on the run's `watch.container_scan`
  event, read back by the next pass), and both absence rules — two consecutive absent scans and a
  heartbeat `ctr=absent` — wait for it. A run never seen is `unknown` (no finding) and, past
  `[watch] absence_grace_s` (default 900 s) of running, a `never_appeared` warn finding an operator
  reads, never a critical and never a repair. The scan's node list now keeps the heartbeat frame's
  own lease order instead of sorting it, so an ordered or partial rank set can no longer swap
  node↔rank and fake an absence.
- The watch no longer fails a healthy run from a stale log-channel heartbeat frame: the live
  container probe is authoritative, channel `state`/`tail` never prove boot death, heartbeat frames
  carry `probe_t` and contribute only while fresh (`[watch] heartbeat_fresh_s`, default 180 s), and
  log source ages are aged from `at_t`/frame time. Deliberate teardown is a first-class open-run
  state (`stage_runs.finalizing_at`, schema 38) set before the executor's `finally` teardown and
  cleared only when the next leg's container is confirmed; the run is `quiet` for
  `[watch] finalize_grace_s` (default 600 s, then dead) and its own receipt covers the post-receipt
  window. `fail_dead_run`/`fail_fatal_run` revalidate against the fresh run, item, evidence and
  lease, finished stage runs are immutable (shutdown relabel and interruption repair use the
  explicit audited `reclassify_stage_run`), and item requeue is a CAS transition. The log channel
  keeps retrying transient `sparkrun logs` remote errors as `unreachable` instead of killing the
  channel and its heartbeat, and keeps its boot tailers until the job stream opens.
- A support item that recorded a deploy wait under one build is no longer
  stranded after that deploy: each wait carries the build identity (`git
  HEAD`), startup clears every wait whose build differs from the running one
  with an `item.deploy_wait_cleared` event (free, not an attempt), wakes the
  dispatch loop, and routes an item still inside an owner boundary to its gate
  instead of leaving it silently blocked. `health.waiting_on_deploy` lists the waits with their
  recorded and deployed heads and whether this build satisfies them. The clear
  also corrects the gate's stored handling record (the state the board renders):
  the state returns to the item's real status, the waiting reason loses the
  deploy prerequisite, and the holder stays only while it is still live, with
  the old values recorded on the event. A wait an older daemon landed is
  corrected on the next startup with `item.deploy_wait_state_corrected`, so the
  repair is idempotent and never emits a duplicate clear.
- One live gate per item+stage: opening a gate voids any older pending gate on that stage with
  `superseded by <new gate id>` and a `gate.voided` audit event, and dispatching or requeueing a
  stage voids the stage's pending factory-handled gates (an owner boundary gate survives and
  still holds the item). A tier-3 technical escalation left behind by an approved-and-re-dispatched
  item is therefore no longer an escalation parking lot; startup supersedes legacy duplicates
  one line per gate, and `health.duplicate_pending_gates` makes any recurrence visible.
- A scheduler pause set during an in-flight support turn is honoured by the
  attempt loop: no further `omp` child is spawned, the run finishes as `paused`,
  and the item returns to the same stage with the reason recorded, instead of
  exhausting the retry into an approval card after a restart reaps it.
- `awaiting_approval` is the owner's queue on the support track: a support
  transition without a pending owner gate lands the item `blocked` with the
  reason recorded, and `health.awaiting_without_owner_gate` lists any leftover
  (for example a technical gate deferred after the fact). Approval is covered
  too: resolving an owner gate calls the same check, so a decision approved
  while another unresolved gate holds the item can no longer strand it in
  `awaiting_approval`. Startup repairs any such leftover once per item (reason
  `no owner decision pending (gates: …)`, audit event, actor recorded) and
  names it in an info line; the support card derives its sentence from the
  item's gates, so a row with only resolved gates renders the repair alert and
  no owner controls. Production work is never blocked by it: a deferred owner
  gate carried by a support item returns the item to `queued` at its stage with
  a reason naming that item, and `health.production_waiting_on_delegation`
  reports “waiting on delegated support item X” without flagging it.
- A support authoring turn whose diff against the branch base is empty publishes
  no branch or PR: it records a receipt and a `no_pr_reason`, and `/api/prs`
  carries `changed_files` so the board keeps zero-diff rows out of the branch
  list.
- Payload size and shape no longer fail a stage into a triage cascade: a troubleshooting `reason`
  over 2,000 characters is cut with a `…[truncated]` marker and the original length is recorded,
  an escalation object carrying extra keys keeps `kind`/`question`/`options` while the dropped keys
  are named in the `payload_truncated` record, and a non-object escalation is refused with its type
  and expected shape in the message.

## [0.1.0] - 2026-12-06

First versioned release of the live control plane.

### Added

- Two-track work pipeline: the production five-stage flow and the support
  four-state queue, with discovery, fit, pre-production, performance, and
  inclusion handlers.
- Decision, interrupt, and exhaustion gates; node leases and fences; PR-only
  delivery.
- DAG board with source, state, origin, critical path, readiness, and the 7-day
  Shipped view, updated live over SSE.
- Full-parity CLI and JSON REST API over one SQLite state store.
- `autofactory --version`, the package version in `GET /api/status`, and a
  version badge on the board.
