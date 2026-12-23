# Repository Guidelines

`autofactory/` is a self-contained Python 3.12+ project: a workstation control plane
(`autofactoryd`) that automates the full lifecycle of `sparkrun` recipes on the WOPR DGX Spark fleet.
The core (DB, scheduler, executor, CLI client) is stdlib-only; the daemon transport is the optional
`web` extra (Django 6.1 + uvicorn + WhiteNoise) declared in `pyproject.toml`.
It is a standalone uv project living inside the `sparkrun-recipe-registry` clone (untracked in git as
of 2026-12-03). When it lands in git, the parent repo's rules still apply: American English, no
cluster addresses or secrets in tracked files, explicit-pathspec commits on the shared tree.

## Project Overview

- Each candidate is a work item in one SQLite state store on one of two tracks. Production-bound work
  advances through `discovery (fresh candidates, held) → fit_assessment → pre_production →
  performance_assessment → inclusion_assessment → done|retired`; the production track also carries
  deterministic `asset` cards (`kind=asset`, stage `asset_acquisition`, transition
  `asset_acquisition → done|retired`) for missing checkpoints and container images. Support work
  (research, development, updates, troubleshooting) has its own queue and four states:
  `backlog → researching → authoring → verifying → done|retired`. Both tracks share the terminal states.
- One asset card = one content-keyed acquisition: downloads key on
  `download:<normalized repo>@<revision>` and builds/pulls on a consumer-independent content key
  `build:<sha256(BuildSpec + Dockerfile content)>` (schema 40's live
  `spec.asset.requirement_key` index), deduplicated across consumers and support cards; legacy
  `build:<consumer>:<digest>` cards remain reusable by base-digest lookup. Build admission validates
  the fit requirement against the consumer: `recipe_path` must exist in the checkout (or declare
  `new_recipe: true`) and checkpoint, GLP vector label/repo and runtime must not contradict the
  card. Consumers never acquire inline: they call `ensure_asset_for_consumer`, which creates/reuses
  the card and adds the dependency `asset → consumer`; the scheduler skips the consumer
  `blocked_by:<asset>` and requeues it queued at its current stage with no attempt consumed. A
  download card missing a checkpoint size (support cards carry no fit payload) resolves it from
  Hugging Face metadata before storage admission; unknown metadata leaves the size unset and
  admission refuses `size-unknown`. Done asset cards stamp `shipped_at`, count in Shipped and the
  daily report, and carry `spec.no_pr_reason` (no repository change).
- Every item records a `source` — `discovery` (landed by the discovery sweep), `operator` (manual
  UI/API/CLI request), or `maintenance` (pin moves, refreshes, updates) — set at creation and shown as
  the card's origin on the Work DAG.
- Reaching `done` stamps `shipped_at` and moves the card to the **Shipped** page, a descending board of
  items shipped in the last 7 days (`GET /api/shipped`); older rows drop off the view but stay in
  SQLite as history. Reaching `retired` leaves the board without appearing on Shipped.
- Gate contract: four decision gates (`post_fit`, `license_unlock`, `asset_acquisition`,
  `ship_or_retire`), one interrupt gate (`unknown_exception`), and one exhaustion gate
  (`failure_triage`). Unresolved gates block every stage advance except retirement.
  One gate is live per item+stage: opening a gate voids any older pending gate on the same
  stage (`superseded by <new gate id>`, `gate.voided`), and dispatching or requeueing a stage
  voids that stage's pending factory-handled gates — an owner boundary gate survives, because it
  is what dispatch waits on. Startup supersedes legacy duplicates and
  `health.duplicate_pending_gates` lists any that appear later.
  `awaiting_approval` is the owner's queue on **every** track: the transition requires a pending
  owner gate, and `db.open_gate(pause_item=True)` writes the gate and parks the row in one
  transaction (a pending owner gate lands `awaiting_approval`; a deferred or technical gate lands
  `blocked`). A bare transition into `awaiting_approval` with no pending owner gate raises, a
  deferred owner gate carried by a support item returns the item to `queued` at its stage with a
  reason naming that item, and `health.awaiting_without_owner_gate` lists any row parked with no
  owner gate. Resolving an owner gate runs the same repair, and daemon startup returns every
  gate-less `awaiting_approval` row to its queue (`item.awaiting_approval_repaired`); the watch
  pass sights a gate-less awaiting row without the stall age bound and its `requeue_item` repair
  re-queues it. `health.production_waiting_on_delegation` reports the delegated waits as “waiting
  on delegated support item X”, never as unhealthy. Only owner boundaries (licence, credentials,
  external access, spend, production ship/retire, CVSS>7 security, and an operator request) are
  owner-facing: `gates.escalation_is_owner` is the one escalation classifier — a download, build
  or retry requirement is a technical failure routed through the failure pipeline
  (`gates.route_technical_escalation` → resolver case, gate stays deferred), and
  `db.escalate_gate` refuses a technical kind.
- Owner-gate autonomy: routine owner gates do not wait for the operator. When the gate type and its
  decision class are both switched on, the decision is taken **at creation**: `FactoryDB.open_gate`
  consults the live policy and, when it can decide, writes no gate row — one
  `autonomy.auto_approved` item event records the class, decision and evidence, and the item takes
  `gates.default_transition` in the same transaction. If another gate holds the item, the event is
  recorded and the target is applied when the last gate clears. A switched-off class keeps the
  pending-gate path, which a `policy` resolver still drains at startup recovery and before every
  scheduler tick (actor `policy`; audit `gate.resolved` + `gate.auto_resolved`). Decisions are
  fail-closed: `post_fit`, `license_unlock`, owner-stamped `asset_acquisition` whose requirements
  are downloadable or buildable, and an owner-boundary `failure_triage` with an explicit
  `details.on_approval` approve; an `asset_acquisition` gate carrying external access, credentials
  or a license stays pending (only the owner may grant those), as does any asset gate whose
  boundary is `access`/`credential`/`licence`;
  `ship_or_retire` approves only its own `details.recommendation` when it is ship/retire (a
  `retest`/absent recommendation stays pending with one deduplicated `gate.auto_resolve_skipped`
  event, as does a boundary triage with no explicit action). An enabled class whose evidence
  refuses (a re-pin without a boot receipt) writes the pending gate with that refusal.
  A re-pin ships only from a recorded `spec.repin.trigger` (`security`, `improvement`
  above +5 % at the paired cell, `repair`, or `operator`); drift alone retires from
  Discovery with `no_trigger`, and a verified CVSS>7 security boot waits on the
  `security` class (off by default, never auto-approved). The live
  switch is one boolean per
  gate type in `<state_dir>/gate-autonomy.json`
  (`gate-autonomy.json` wins over `[gates.auto_approve]` defaults, missing entry = true, atomic write,
  malformed file keeps the last good policy and surfaces `file_error`); `GET/POST /api/gates/autonomy`
  reads it and flips one type (`gate.autonomy_updated`). The same document's `decision_classes` map
  holds one stable switch per derived class (`post_fit`, `model_download`, `spend`,
  `container_build`, `failure_triage`, `repin`, `security`, `ship_or_retire`, `external_access`, `credentials`,
  `licence`, `ambiguity`):
  `autonomy.decision_class()` derives the class from the gate's requirement kinds first — build is
  `container_build`, download `model_download`, verify/retry `failure_triage` — then its
  `boundary`; defaults keep routine classes on while outside access, credentials and licenses
  default off (and `ambiguity` can never be enabled), and a gate resolves only when its class and
  type switches are both on, read from the file each tick (`POST /api/gates/autonomy` with
  `decision_class`). `autonomy.overview()` is the one row model every surface renders — the gate
  types, the extra switches (`pr_merge`) and the decision classes with label, effective on/off,
  executable flag, enablement text and live holdings (count, three titles, remainder) — and the web
  panel, the TUI Autonomy screen and `autofactory autonomy [show]` all render its rows; keys are
  composite (`gate_type:<name>`, `switch:<name>`, `class:<name>`) and
  `autofactory autonomy set <key> on|off` writes through the same setter as the web form and the
  two API bodies. A class key this build does not know is kept, ignored and surfaced as
  `ignored_keys` (warned once, shown on the Inbox and by `autofactory autonomy`) instead of
  rejecting the whole file; a known key with a non-boolean value still rejects it wholesale. The
  `ambiguity` class reads as "Not auto-approvable" and lists the live cards
  it holds (three titles, then a count); it has no switch. A re-pin item's `ship_or_retire` card
  is its own `repin` class (on by default: the owner's own rule): `db.open_gate` records
  `details.repin` from the item spec's resolved pin diff, the item's own receipts and its verified
  security block (`repin.py`), and `autonomy.resolve_owner_gates` hands that card to
  `repin.decide`, which approves only a healthy boot receipt carrying the new pin, a quality cell
  inside its recorded band (or `quality.not_applicable` recorded by the lane), and a decode cell
  inside the item's band of a same-window `throughput.paired_baseline`. Any missing or failing
  piece is a terminal refusal: the gate resolves `REJECTED` with `details.repin.refusal = {code,
  detail}`, the note names the code, and the item retires when this gate is its last blocker. The
  codes are `missing_pin_diff`, `missing_boot_receipt`, `boot_unhealthy`, `missing_quality_cell`,
  `quality_regression`, `missing_security_evidence`, `security_tolerance_exceeded`,
  `missing_paired_baseline` and `performance_regression`. A retire recommendation keeps the
  `ship_or_retire` class; on a re-pin card it closes the card and never attics the shipped arm.
  The class also ingests:
  `repin_ingest.promote_repin_discovery` runs from the tick (before the pause fence, like the gate
  pass) and promotes executable re-pin cards out of Discovery to `fit_assessment`, stalest pin
  first. Promotion is budget-driven: it proceeds while the operator spend budget's remaining
  money (`spend-budget.json`) covers each item's expected cost and refuses with `budget_exhausted`
  — carrying `remaining_usd` — when it does not, or when no `total_usd` is set so the remaining
  money is unknown. The ceilings (`per_tick`, `per_day`, `max_in_flight`) and the stage's
  `enabled` live in the `intake_repin` policy of `<state_dir>/stage-policies.json`, ship at
  `0` = no ceiling, and are edited through `PUT /api/discovery/track` (web, TUI, CLI);
  `[scheduler.repin]` and its `AUTOFACTORY_REPIN_*` env overrides only seed the first store
  creation, and the loader still refuses a negative or a per-tick above a non-zero per-day
  instead of clamping. A `cap_in_flight` refusal names the binding ceiling, its value and its
  source (`default`/`file`, the store's view) as does `/api/status`'s `repin_limits`, which
  renders an unset ceiling as `null` with `budget_driven` and carries the budget's
  `remaining_usd`. No card inherits another card's boot: cards resolving to the identical pin move
  are separate measurements, each promoting on its own, and the in-flight cap counts cards. A card
  left at `inclusion_assessment` by the retired link mechanism (a `spec.repin.group` and no
  receipt of its own) is moved back to `fit_assessment` once by
  `repin_ingest.requeue_unmeasured`, with the group kept as `spec.repin.former_group` for display.
  `levels.retest.per_item` (default 1, minimum 0, set with `autofactory budget set
  retest.per_item=N`) bounds how many times a card may be booted: a card that already dispatched
  its own Performance Assessment is refused `retest_budget_spent`, so `0` refuses every pin boot
  and a gate refusal closes the card terminally. It refuses on the card with `needs_agent`,
  `duplicate_pin`, `recipe_missing`, `budget_exceeded`, `nodes_unavailable`, `cap_in_flight`,
  `retest_budget_spent` or
  `validation_failed` (the recipe already fails `workspace.run_recipe_validate`, the same
  `sparkrun recipe validate` plus tracked-text screen Pre-Production runs; the refusal records the
  error code, path and line). A pinned recipe that fails validation in Pre-Production is terminal:
  the card records `spec.repin.validation_failure` and goes to troubleshooting, because re-running
  the same turn does not fix what the file already says. A pin finding whose target is not a
  recipe YAML (a mod script or other non-recipe file) cannot be screened by the re-pin lane: the
  updates ingest routes it to `support/backlog` as kept work, and reconcile routes any legacy
  card with a non-recipe target there once with code `not_a_recipe`.
  Pre-Production stages the card's pin as a workspace-only `recipes/<lane>/zz-<stem>-retest.yaml`
  probe beside the shipped file (`repin.retest_probe`, event `preprod.retest_probe_staged`) and
  records `spec.retest = {original, probe, pin}`; the authoring turn, the pin check, the ABBA pair
  and the receipt all name the probe, while the receipt's `recipe_path` is `spec.retest.original`.
  A pin line the factory cannot place is terminal (`repin-pin-not-applied`). The ship PR edits the
  shipped recipe's pin line only — no index row, no lane footnote, no probe file — and
  `open_update_keys` keeps a refused pin's key, so it never re-lands.
  Security is declared by the arm, never discovered: `metadata.security.cves` in the shipped
  recipe names the CVEs its pin patches, census check H copies it to `spec.security` without a
  fetch, and `security.py::verify` resolves each CVE at Performance Assessment and again at
  decision time against GitHub advisories (`cvss.score`) and the CISA KEV catalog, caching each
  fact with its source, `fetched_at` and field in `<state_dir>/security/advisories.json` under a
  24-hour bound. A verified CVSS at or above 7.0 widens the band by `2 + (cvss - 7)`, a KEV hit
  adds 5 more, and the ceiling is 15%; no declaration, an unverified one, or an offline source
  keeps the base 5%. A declared CVE with no resolved advisory refuses `missing_security_evidence`;
  a recorded band above the recomputed policy band refuses `security_tolerance_exceeded`. A
  shipped security-tolerated regression also writes `metadata.security` (`cves`, `max_cvss`, `kev`,
  `evidence[]` with `source`/`fetched_at`, and `regression` with the pin, metric, cell, measured,
  baseline, delta, tolerated band and receipt) and a `## Security re-pins` bullet in the lane
  README, and records `spec.security` on the card.
  Every path that opens an owner
  card derives its gate type,
  `decision_kind` and owner `boundary` from the requirement kinds
  (`gates.requirement_decision`): download/build is `asset_acquisition`, verify/retry is
  `failure_triage`, and only a set with no concrete kind (an unpriced money commitment) is a
  `spend` boundary; a cost label beside concrete kinds never widens them to spend, and the card's
  question and why name each requirement (repo@revision, image tag, stage to retry, host
  constraint). The same document carries a top-level
  `pr_merge` switch (default true) for the merge-lane pass. The pass reconciles every open
  `autofactory/` PR through `request_pr_merge`, the board Merge button's own path: it links the PR
  to its item by recorded URL, `spec.support.artifacts.pr_url`, branch, or the body's
  `Support-track work for` marker naming the item id, and fails closed on an unknown or ambiguous
  owner. Readiness is content state, not only `done`: an owning item is eligible when it is done,
  retired by the inclusion stage's own retirement PR, or when the live head equals the commit the
  item authored and validated (`spec.support.artifacts.commit_sha` + `last_validation.ok`) while no
  support turn is actively authoring and no newer non-terminal attempt of the same work exists.
  Clean PRs take the free lane slots before dirty ones; a dirty PR is queued for the merge
  worker's own rebase and a dirty blocked job gets its rebase repair card even before GitHub calls
  it mergeable. Skips
  are fail-closed and deduplicated (`pr.auto_merge_skipped`), queues audited
  (`pr.auto_merge_queued`). The same pass reconciles jobs and repair cards whose PR left the open
  list (merged → job done, closed → retired, event `pr.merge_job_reconciled`; a queued repair card
  is retired with `item.repair_superseded`, and the dispatcher refuses one whose PR the pass proved
  closed/merged). An open PR is closed only with evidence — its head merged by another PR or
  contained in the base (`pr.superseded_closed`) — and never while a merge job or an active owner
  holds it. A blocked job is re-armed through the board's Retry path only when the owning item is
  still eligible, its repair card reached a terminal state after the job blocked, the PR is open
  and GitHub-mergeable, the head moved past the repair card's record with every check green, and
  at most two auto-retries were spent (`pr.auto_merge_retried`). A blocked job whose conflict keeps
  coming back escalates instead of looping: any of C1 (the same conflicted-path signature after a
  repair ran), C2 (two failed runs on the repair card with `validation_failed`/`hygiene_error`),
  C3 (the two-retry bound spent with the head still the card's recorded one) or C4 (terminal card,
  head equal to the job's) opens one owner `failure_triage` gate with `boundary=structural_change`
  and `details.conflict`, and the job stays `escalated` (`retry_escalated`, `escalated_to_owner`)
  until the owner picks `approve` (one more repair with the note, one retry slot), `reject-and-close`
  (close with the conflict evidence, `closed_reason=owner_declined`) or `reject-and-leave` (stay
  open, stop retrying, `owner_declined_open`). The choice travels in the decide route's `option`
  field (CLI `--option`), validated against `details.agent_options`. Every published PR also has one
  `pull_requests` row (schema 34): publish sites write it, the pass follows each open view's state
  (`open`/`conflicted`/`green`, sticky `merged`/`closed` with `terminal_at`), and adopts every
  orphan `autofactory/<id>` branch into a done `item-pr-<N>` card so no PR is permanently unowned;
  `agent/*`/`fix/*` are recorded `factory=0`. A fresh workspace branch starts at
  `refs/remotes/origin/<base>` and `commit_and_push` rebases before pushing, aborting with
  `base_sync_conflict: <paths>` (classified `rebase_conflict`) rather than opening a born-conflicted
  PR. `autofactory pr reconcile` is the
  read-only dry run (queue/repair/close/wait + reason per PR); `--apply` executes it. Technical and
  delegated gates, `unknown_exception`, deferred owner gates and discovery candidates are never
  touched; a non-re-pin discovery candidate still needs the operator's accept/reject, and
  switching a type off leaves its gates pending.
- Active-time accounting: `active_time.ActiveClock` keeps durable accrued active seconds in
  `active_clocks` (schema 41) keyed by wait/TTL/run/watch identity. Process downtime, pause,
  deploy fence, spend stop, zero or saturated caps, no capacity, exclusive waits and retry holds
  freeze accrual; wait expiry, lease/reservation TTLs, open-run budget time, watch/resolver/stuck
  gate ages and the troubleshooting episode bound read active time, so factory inactivity never
  retires or expires work. `pause`/`resume` rebase the clocks at their exact instants and
  `startup_recovery` marks a process-start cut before recovery or sweeps.
- Item budget: every card carries its own allowance in `spec.budget` (`allowed_h`,
  `allowed_usd`), written by `FactoryDB.create_item` from an explicit spec pair, else the Budget
  live budget document's factory row (`budget.json`, `[budget] file`), seeded once from
  `spend-budget.json`'s `item_default_budget` else `[budget] item_allowed_h` /
  `item_allowed_usd` (default 12 h / $3); a stream row wins over the factory row. `spec.budget.origin`
  records the level (`card`, `factory`, `stream:<track>`): inherited cards follow a level change and
  operator edits do not. `estimates.item_ceiling` is the most one card may ever hold: its own
  allowance plus one pass of its track's declared step rows from the same levels document.
  `FactoryDB.set_item_budget` validates (> 0 h, >= $0, finite) and writes with
  `item.budget_set` (before/after, actor, note); `POST /api/items/<id>/budget
  {allowed_h, allowed_usd, actor, note}` is its route, and `autofactory budget backfill [--apply]`
  is the idempotent one-off that writes the default on existing cards (prior pair and replaced
  extensions recorded in `spec.budget.history`). `estimates.budget_overage` (from
  `runtime._settle`, a stage transition only) compares every `stage_runs.cost_usd` and
  `estimates.run_effective_seconds` (open runs count active time only, interrupted excluded,
  never capped per stage) against the allowance plus grants.
  A genuine overage is settled by `gates.settle_budget_overage` — never an owner gate: inside the
  ceiling it extends the allowance by measured + the waiting step − allowed
  (`db.extend_item_budget`, `item.budget_extended` with `automatic: true`), and past the ceiling it
  retires the card with a recorded verdict (`item.budget_exhausted`, rendered in the daily
  report's System notices). The scheduler's spend fence bounds actual spend, so this path stops
  asking rather than spending past the operator's budget; within budget nothing is raised.
  `autofactory gates reconcile [--apply]` (API `POST /api/gates/reconcile`) settles any legacy
  `origin=item_budget` card to its verdict and voids it, re-homes technical escalations, and
  returns gate-less `awaiting_approval` rows to their queues.
- Spend budget: `spend.py` derives measured spend per half-open UTC window (daily/weekly/monthly)
  from `stage_runs.cost_usd` (started inside the window) plus item-attributed node-hours, which are
  priced only when the operator sets `node_hour_usd`. Schema v13 records each stage turn's omp
  `model`/`provider`; discovery turns have no stage-run row and are not in the ledger. Approved
  owner gates' declared `cost_usd` is reported as `class_committed` beside measured spend and never
  added. The brake keys (`window`, `total_usd` null = no budget, `thresholds`
  `warn_pct`/`pause_pct`/`stop_pct` null disables a tier, `pause_classes`, `limits`,
  `node_hour_usd`) live in the one budget document (`budget.json`, `[budget] file`), seeded once
  from `spend-budget.json`; a missing document is seeded, and a malformed or unknown-version file
  keeps the last good document, surfaces `file_error` and refuses writes.
  `GET /api/spend` is the read surface (always 200; `configured: false` when unset) and
  `PUT /api/budget` validates, writes, pushes inherited cards down and audits `budget.updated`
  before/after; `POST /api/spend/budget` is gone. `POST /api/spend/backfill` /
  `autofactory spend backfill` is explicit, idempotent transcript
  backfill and never automatic. Schema v26 adds derived spend history: `spend_rollups` holds one
  absolute row per day/week/month bucket (agent spend, approved owner-gate reserved cost, turns,
  distinct items) recomputed from `stage_runs` and gates, never authoritative. The migration
  backfills it (bounded to the last 400 days / 60 weeks / 60 months), the seeded `spend-rollups`
  task (300 s) refreshes the open bucket and any closed bucket a missed tick left, and absolute
  upserts inside one `BEGIN IMMEDIATE` transaction make a retry or a racing pair converge.
  `GET /api/spend/history?range=hour|day|week|month|quarter|year` returns a dense series (fixed
  24/30/12/12/8/5 points, totals included): closed buckets from one indexed rollup read, the open
  bucket and the hour range from bounded raw reads, with one grouped raw pass as the fallback for
  a missing closed bucket. Raw `stage_runs` rows are kept for audit. Enforcement composes with gate
  autonomy as a suppress-only layer:
  pause keeps the configured classes pending with one stable skip reason, a `class:<c>` limit keeps
  a gate pending when its declared cost would cross the limit, and a hard stop refuses new dispatch
  as `at_spend_budget` (a track limit as `at_spend_limit:<track>`) after the merge/repair early
  returns, so running work and the mechanical lanes continue. Scheduled discovery refuses once per
  window under a stop (`discovery.scheduled_skipped`); health reports queued work as
  `spend_budget_reached`, never starved, and names the stop in its banner. The scheduler reads the
  budget once per tick and hands the same snapshot to the gate pass and dispatch; tier events
  dedupe per `(window_start, tier)`. The board shows a plain-value band with an inline SVG (solid
  spend, dashed budget, dotted projection) on every page; the Budget page at `/board/budget/`
  instead draws the spend-over-time history series with a range selector; its rows form is
  `budgetpage.rows(report)` (every card, per stream, per step, this window), each row showing the
  stored value, the effective value and its source, and it writes through `PUT /api/budget`.
  `autofactory budget show|set|inherit|reseed|spend` and the TUI `BudgetsScreen` (key `b`) render
  the same rows. Scheduler caps live in the document's `caps` section (`GET/PUT
  /api/scheduler/limits` are views over it); `autofactory scheduler limits reseed [--apply]` is the
  only re-apply of the one-time support-cap seed, and `scheduler-limits.json` is never read again
  after the document exists.
- Discovery candidates are keyed by `model_repo`, or by every `source_urls` http(s)/HF repo identity
  when a runtime has no repo; the sweep compares every URL against existing items and refusals, so
  an hourly run does not re-land a runtime through a different first URL. A deterministic
  `schema_error` is recorded `failed` but is not retried on the 60 s backoff; it waits the task
  interval, while transient failures keep the existing bounded backoff.
- Every candidate is also matched against `recipes/**` and `attic/**` (`recipe_index.py`) by
  org-stripped model repo, served model name, normalized model family, exact repo+revision pair,
  and steering capability (model family + checkpoint + GLP vector repo/revision). A feature card
  (weightless/steer/GLP/plugin) needs structured identity (`model_repo` or named model, runtime,
  vector repo/revision); missing or ambiguous identity is refused `identity_required`. A shipped
  capability match is refused `duplicate_capability` unless the candidate facts prove a new vector
  repo@revision, checkpoint or quant against every matching arm; a new runtime route for an
  already-served model+vector capability opens one pending owner `post_fit` gate
  (`owner_gate_required`, `spec.owner_gate_required`, details boundary cutover) instead of
  creating an asset. An archived capability match is rejected `deprecated_attic`.
- A deterministic screen (`discovery_screen.py`) runs before any candidate reaches the queue and
  records one reason code per rejection in the sweep's `screen_report` (also a `screened out: …`
  progress line): `already_published` (same recipe stem or model id/served name in `recipes/`),
  `in_pipeline` (a non-terminal item matches its model repo, title, URLs or steering capability;
  retired/done are terminal), `ring_topology` (the candidate text names a switchless/ring fabric,
  which the six-node switched CX7 fleet cannot build), `exceeds_tp6` (computed in
  `minimum_tp_nodes` from the parameter count at `FLEET_USABLE_GIB_PER_NODE`/4-bit weight density/
  `RUNTIME_OVERHEAD_FACTOR`, or a stated TP above 6), `superseded_by` (a live recipe of the same
  family carries a higher version token; the reason names the successor), `duplicate_variant`
  (normalized `(family, size, quant, runtime)` equality against a shipped arm, a queued card, or an
  unlanded authored arm; it cannot be overridden), `duplicate_capability`, `identity_required`,
  `owner_gate_required`, `low_confidence` (`discovery_quality.py::score_candidate` >= 50, naming
  every signal), `existing_better` (a same-family shipped arm plus an evidence/math/availability
  signal), `supersede_required` (the newest matching arm's checkpoint token is older than the
  candidate's trailing 4-digit token, so a later build needs an accepted supersedes link), and
  `deprecated_attic`. A rejected candidate writes no item; `why_not_duplicate` is verified against
  the candidate's structured facts on every matching arm, never accepted as free prose.
- A refusal in `REVIEWABLE_REASONS` (`existing_better`, `low_confidence`, `supersede_required`)
  may be adjudicated once by `discovery_review.review_refusal` (stage
  `discovery_screen_review`, prompt `prompts/discovery_review.md`, tools `read`): one bounded turn
  reads the card verbatim, `screen`, `quality`, every shipped arm of the matched family and a
  census brief, and answers `admit`, `supersede <recipe_path>` or `reject`. `admit`/`supersede`
  let the card proceed (a supersede hint is stored as `spec.supersedes`, never as a ship
  decision); `reject` keeps the screen reason with the reviewer's reason prefixed `review:`. At
  most `[discovery] review_per_sweep` (default 3) turns per sweep, then `review_skipped: cap`;
  every error, timeout or unparseable answer keeps the original refusal and the
  `discovery.finished` payload carries `reviews`, `reviewed`, `admitted` and any `raw_tail`.
  A card the screen exempts (an accepted supersedes link, or a `supersede_required` card the
  pipeline already lets through) never reaches the reviewer. An admitted card stores
  `spec.screen_review`, and `intake._screen` accepts that card only for the exact reason the
  reviewer admitted; a supersede verdict is still excused by its revalidated link.
- Every candidate carries a deterministic bullshit score (`discovery_quality.py`, weights in one
  table: `no_sources`, `model_without_repo`, `model_without_hub_url`, `no_weights_signal`,
  `claim_without_evidence`, `impossible_quant`, `quant_dtype_conflict` (a 16-bit dtype, or FP8
  without FP4, on a 4-bit-class card; FP8 weights with FP4 experts is DeepSeek's documented
  hybrid), `license_gap`, `license_conflict`, `thin_novelty`; bands clean < 25, caution 25-49,
  suppressed >= 50). An accepted card stores `spec.quality = {score, band, signals}` and the
  Discovery page renders it.
- The sweep injects `census`: the tracked `tools/recipe-census.json` snapshot (recipes, attic, one
  row per family), the live queued Discovery cards, and the authored-but-unlanded arms, replacing
  the old 80-name sample. A snapshot whose `source_commit` differs from `HEAD` logs `census_stale`
  once and is still injected, flagged. The review payload carries the same census and the card's
  quality. The census is capped at `recipe_census.CENSUS_BUDGET_CHARS` (120,000 chars; the prompt
  rides on stdin, so the model context is the limit): over budget it keeps the newest
  `CENSUS_KEEP_ENTRIES` rows per list, keeps per-family/quant counts for the rest, and names the
  omitted count in `census.summarised.marker`. `OmpRunner.run_stage(max_prompt_chars=…)` refuses a
  prompt that is still over the discovery budget with `prompt_over_budget` and the measured size.
- A targeted run (`POST /api/discovery/run {"mode":"targeted","context": …}`) is the operator's
  request alone: the runtime extracts up to 20 URLs, the sweep skips the sources file, a blank
  request is refused before any `omp` call, and the card stores `spec.discovery_mode`,
  `spec.operator_request`, `spec.operator_urls`. One Discovery turn runs at a time; a second is
  refused `409 discovery_running`.
- A Discovery candidate may carry `supersedes {recipe_path, served_model_name, why}`.
  `discovery_screen.py::validate_supersede` checks it when the card is created; first match wins
  over `malformed`, `missing_reason`, `wrong_card_kind`, `same_path`, `missing_recipe`,
  `retired_only`, `no_served_id`, `served_mismatch`, `claimed_elsewhere`. A refused link is stored
  as `spec.supersede_refused` and the card lands unlinked.
- A validated link overrides two screen rejections: `already_published` and `supersede_required`.
  Every other reason still rejects the candidate.
- The `supersede` decision class (`autonomy.py`, default off, `executable: True`) is the ship gate
  that removes the old recipe; with it off an approved swap waits for the owner. A re-pin or
  maintenance card naming another arm's file is refused `foreign_recipe` at Pre-Production and lands
  unlinked.
- Pre-Production re-asserts the authored recipe's served id against the link before a boot is spent
  (refusal `served_mismatch`); `pipeline/inclusion.py` lands one commit: the new recipe, the old
  file in `attic/<lane>/` with an `ARMS-MANIFEST.md` entry, the removed root README row and lane
  footnote, and only those mods/Dockerfiles no other live reference names.
- The artifact census is deliberately conservative: a mod or Dockerfile is removed only when no
  tracked file outside the old arm's own tree (and `attic/`) names it; anything ambiguous is kept
  and listed in the manifest.
- A deploy wait carries the build identity it waited on (`autofactory.identity.code_identity()`:
  `AUTOFACTORY_CODE_HEAD` else `git rev-parse HEAD`). Startup clears every support wait recorded
  under a different build — the prerequisite is stamped landed, an `item.deploy_wait_cleared`
  event records it as free (never an attempt), and the dispatch loop is woken — while a wait
  recorded under the running head, or under an unknown identity, is left alone. An owner boundary
  still holds: a pending owner gate lands `awaiting_approval`, and `health.waiting_on_deploy`
  lists each wait
  with its recorded and deployed heads and whether this build satisfies it. The clear also corrects
  the gate's stored handling record, because that record is what the board renders: the state becomes
  the item's real status (never `waiting`), the waiting reason loses the deploy prerequisite, and the
  holder stays only while that support item is not done or retired; the old values travel in the
  event. A wait an older daemon already landed is corrected the same way on the next startup with an
  `item.deploy_wait_state_corrected` event (no duplicate clear), so the repair is idempotent.
- LLM use is confined to ten bounded `omp` turns (discovery, fit, pre-production, inclusion,
  troubleshooting, backlog, researching, authoring, verifying, updates) with strict JSON output
  schemas
  (`autofactory/prompts/*.md`). `performance_assessment` is deterministic Python — no LLM.
  Support turns run only when `[scheduler] support_dispatch` is true; that track still ranks
  with the switch off (only merge jobs are kept, and the backlog handler is always registered),
  so the Merge button never depends on the switch.
- Cluster work runs over SSH from the workstation to the head node; every run streams a
  self-contained tar bundle to a per-run staging dir on the head and removes it in `try/finally`.
  The head's repo checkout is never read.
- Delivery is PR-only: disposable `git clone --no-hardlinks` → validated edit → push
  `autofactory/<item-id>` → `gh` PR against `littlecedar/sparkrun-recipe-registry`. Only a
  non-empty diff against the branch base creates a branch; a turn that changed nothing records
  a receipt and a `no_pr_reason` instead, and `/api/prs` carries `changed_files` so the board
  keeps zero-diff rows out of the branch list.

## Architecture & Data Flow

```mermaid
flowchart LR
  CLI[bin/autofactory CLI] -->|HTTP + SSE| API[REST API + Web UI]
  API --> DB[(SQLite WAL factory.db)]
  SCH[Scheduler tick] --> DB
  SCH --> POOL[ThreadPoolExecutor]
  POOL --> PIPE[pipeline/* stage handlers]
  PIPE -->|stage turns| OMP[omp JSON workers]
  PIPE -->|performance| EXEC[executor: SSH tar stage + sparkrun + watchdog]
  EXEC -->|SSH| HEAD[head node + WOPR fleet]
  DB -->|events table| SSE[SSE /api/events]
```

Startup (`cli.py serve`): load fail-closed TOML → open `factory.db` → sync nodes from `fleet.toml` →
build runtime (SSH client, lease manager, executor, omp runner, thread pool) → reclaim items left
`running`/`troubleshooting` (requeue with a restart budget; support items are reclaimed without a gate,
and a run that finished `paused` requeues as recoverable work) → background reconcile/probe → Django
ASGI transport on uvicorn (default `127.0.0.1:8420`). The scheduler/prober loops start once from the
ASGI lifespan wrapper, never from `AppConfig.ready()`, and the app is an in-process object (no pre-fork).
The scheduler starts **paused**; startup then restores its last intentional state
(`scheduler-state.json`): it auto-resumes when that state was running and recovery opened no
`unknown_exception`/`failure_triage` gate, and stays paused on a first run, when the last state was
paused, when recovery opened such a gate, or when the pipeline is not ready. `scheduler resume`
refuses unless all four production stage handlers are registered (support handlers are optional;
with `support_dispatch` off only `backlog`, the merge job's handler, is required). A pause freezes
dispatch, not decisions: the tick still runs owner-gate resolution (the same decision table, so it
cannot resolve anything a resumed tick would refuse), while the merge/repair queueing pass,
`_dispatch_one` and every pooled stage handler stay fenced — the handler re-checks admission before
it creates a stage run and requeues the item with a `dispatch.refused_paused` event; runs already in
flight finish untouched. Lifting a pause consumes a one-time resume token
(`resume_intents`, single use) that a human mints in an interactive surface only: the TUI pause
screen, the board's resume button (the authenticated local user), or `autofactory scheduler resume`
on a terminal. Those surfaces write the row straight into `factory.db`; no API route mints one. A
bare `scheduler resume` keeps the 120 s click-through intent. `autofactory scheduler resume --grant
--instruction "<text>"` instead mints a bounded delegation grant (default 12 h,
`[scheduler.resume_grant] ttl_s`), prints its token once and leaves the scheduler paused; an agent
spends it with `POST /api/scheduler/resume {"intent": "<token>"}` or `autofactory scheduler resume
--intent "<token>"`. A grant records the operator's instruction, granting actor, mint time, expiry
and a non-secret `grant_id`; it is consumed exactly once and the resume event names the consuming
actor plus `grant_actor`, `grant_id` and `instruction`, never the raw token. `POST
/api/scheduler/resume` records the intent's actor, never the body's, so a worker cannot be recorded
as a human. A missing or unknown token is refused `403
scheduler.resume_refused_missing_intent`; an expired grant is
`scheduler.resume_refused_intent_expired` and a reused one
`scheduler.resume_refused_intent_used`, each audited as `scheduler.resume_refused` with the calling
source, the refused actor string and `intent_state` (the 2026-12-10 05:53Z resume recorded
`actor=operator` from a worker session; this contract makes that impossible).

Lease priority follows the same rule: `POST /api/leases` (and `/api/fences`) never infers operator
priority from the loopback transport. The request must carry `X-Autofactory-Operator: <token>`, a
single-use 120 s row in `operator_tokens` that only a human surface mints (`autofactory fleet
reserve|fence` on a terminal, `tools/fleet-fence.py fence` on a terminal against a loopback daemon,
or the board's reserve/fence forms). Anything else — including a forged body
`"origin": "operator"` — becomes an agent hold, with a `lease.operator_refused` event naming the
claimed origin and the token state (`missing`/`unknown`/`expired`/`used`). Operator-class records
intent, not authority: any same-UID process on the daemon host can write the token row, so it is not
a security boundary. A non-interactive actor may self-release only the pause it wrote itself, with the same
actor and reason: `autofactory-deploy` lifts its own pause by actor alone (its resume reason may
differ), while any other worker must match the recorded actor and reason exactly, and the release is
audited with `self_release: true` plus the pause actor and reason. Human-surface actors (`operator`,
`tui`, `web-ui`, `cli`, `web`, `viboard`, `board`, `human`) and unattributed/`unknown` pauses always
need a minted intent, so a request body claiming a human identity cannot lift a pause. A repeated
pause never rewrites the existing attribution: it is audited with `changed: false` and leaves the
pausing actor, source, reason and timestamp in place. The daemon's startup restore lifts only the
unattributed boot pause, never an attributed one.

A separate deploy-pending fence covers the gap where `main` moves past the deployed checkout:
`bin/autofactory-deploy --apply` records the activated head in `<state_dir>/deploy-state.json` and
clears `<state_dir>/deploy-pending.json`. The daemon's own ten-minute `deploy-check` scheduled task
(`scheduled.py` + `deploycheck.py`, seeded at upgrade) compares its pinned `code_identity()` with
`git ls-remote origin refs/heads/main`, the worktree state and the changed paths: a dirty worktree
or a deploy-relevant path change (`autofactory/autofactory/**`, `autofactory/bin/**`,
`autofactory/systemd/**`, `autofactory/pyproject.toml`, `autofactory/uv.lock`) raises the marker
(`behind`); docs/recipes-only advances clear the comparison without a restart and preserve the
recorded deployed code identity; an unprovable path scope fails closed as `behind`; an unreachable
origin or unknown worktree finishes `unknown` and changes nothing; matching heads clear it only on
evidence that changed since the raise (a new process signature, or different heads). The scheduler reads only the marker each tick — no
git call on a tick — and refuses stage, support and merge dispatch with the stable reason
`deploy_pending` while the owner-gate resolver still runs and in-flight runs finish. Queued items
report `deploy_pending`, never starvation; a malformed marker fails closed and its read error is
named in health. Only the deploy command clears the marker; a worker may not. The manual
`autofactory deploy check` command remains for an operator (exit 0 up to date, 1 pending, 2 cannot
prove) and compares the recorded `deploy-state.json` head instead. That comparison is
`deploy.update_pending()`: `deploy check`, `deploy update` (no marker needed; `--dry-run` prints the
deployed/main pair), `GET /api/status`'s `update_pending`, the health banner, the web badge and the
queue viewer all read it. It caches `origin/main` in `<state_dir>/deploy-remote-main.json`, so the
request path reads the cache and never shells out to git.

A shipped re-pin supersedes the image digest and/or model revision it replaced. `inclusion`
records that supersession at ship time (`reclaim.py::record_ship_supersession`, from the approved
ship gate's `details.repin.pin`, kinds `container` and `hf`) into `reclaims` rows with
`reclaim_state='pending'`; the `gc-sweep` reclaim leg then runs one pass hourly. A pending row
older than `[gc] reclaim_grace_hours` (default 24 h) is reclaimable only when no tracked file
references the old value (`git grep -F` over the whole checkout, so `attic/`, docs and tests
count) and no live recipe pin equals it. Per node, an image is removed by its local image id only
when the local image carries the recorded digest and no container — running or stopped — uses it;
an HF revision is removed with `hf cache rm` (never `rm -rf models--*`), and registry packages are
never touched. The row moves `pending -> reclaimed` with the node, freed bytes and exact command
**before** the deletion, and to `failed` with the error if the deletion fails; a receipt lists the
per-node freed bytes and the pool `df` delta. `autofactory gc run --dry-run` prints every
candidate, its reference scan and the estimated bytes; no separate timer exists.

Scheduled tasks are in-daemon periodic work, never systemd timers and never a shell command. The
seeded rows are `deploy-check` (ten minutes, its own worker), `discovery` (hourly, the sole
Discovery driver), `gc-sweep` (hourly, `[gc]`-seeded), `recipe-updates` (daily, 3600 s timeout, due at startup)
`watch` (300 s, 300 s timeout, due at startup; report-only until a live pass is compared) and
`repo_sync` (600 s, `[repo_sync]`-seeded, disabled until a host sets `enabled`; returns a clean
clone to the configured branch with `git switch` — `restored-from:<name>` — and never touches an
off-branch dirty clone, then fetches into `refs/autofactory/repo-sync/<branch>` and only ever
`git merge --ff-only`s a clean, on-branch, strictly-behind clone; every other state is refused with
a reason and no write) and `self-deploy` (300 s, `[scheduler.self_deploy]`-seeded, on by default;
while the scheduler is paused and `deploy-pending.json` is pending it runs the deployed
`autofactory-deploy --apply` in a transient systemd scope, once per head per `retry_after_s`, at
most `max_attempts_per_head`, then records a `self_deploy_failed` event naming the head and the
deploy's last lines; the restart kills the task, so the next daemon start records
`updated <old>-><new>` only once `deploy-state.json` agrees with the running head — a record that
disagrees records a `self_deploy_record_stale` event and the launch falls through to the script's
already-at-main branch (the record's only writer, and the only owner of its drain pause), which the
startup reconcile also forces once with a `deploy.record_stale` event. An owner pause stays because
the script's own resume rule applies).
A row
in `scheduled_tasks` carries `interval_s` (≥60), `at_hour` (a fixed local `HH:MM`, empty for an
interval task), `timeout_s`, `enabled`, `next_run_at` and the last
outcome; `events` carries history. `ScheduledTaskRunner.pass_due` claims due rows in one transaction
(`claim_scheduled_task`: due test, live-signature test and claim write together; a live process
signature is never displaced, a dead one is recovered at startup with `next_run_at=now`) and submits
them to a shared worker, except `deploy-check`, `fence-keepalive`/`gap-sweep`, and `watch` on their
own dedicated workers, so a tick never waits on a handler and a long watch decision pass cannot
delay the deploy check, fence/gap guard tasks, self-deploy, or spend rollups. The handler runs on a watcher-joined
thread: on timeout the row finishes `timed_out` and the worker is freed (the abandoned thread is a
documented limit; `ctx.deadline_at` carries the row's own deadline so a handler loop can stop).
Success sets `next_run_at` through `scheduled.py::next_due`: an interval task is
`finish + interval_s`, a fixed-hour task the next local `at_hour` strictly after the finish (a
failure retries at `min(interval_s, 60·2^(failures-1))`). Missed runs coalesce into one run on the
next pass. Scheduled work is not gated on `scheduler.paused`. Seeding only writes names present in
the handler registry; an unknown name finishes `failed` with "no handler registered" rather than
raising.

The schedule authority is three layers, lowest first: the `TASK_SPECS` seed, `config.toml`
`[scheduler.tasks.<name>]`, then `<config_dir>/schedules.toml` overriding it per key. Every named
task is re-applied on every start, so a hand-edited row is replaced and a deploy restores the
operator's schedule; a fixed-hour task never catches up at startup and never gets
`next_run_at = 0` (`Run now` is the catch-up). `[scheduler] time_zone` (IANA, default
`America/Detroit`) is validated at load. The Scheduled page's per-task form and
`autofactory scheduled set` write `schedules.toml` atomically and apply the row live.

A tick ranks `status=queued` items by `(priority_tier, weight, created_at, id)`, where
`weight = estimate_h − transitively blocked hours`; it CAS-transitions `queued→running` and submits
the stage handler to the pool. At dispatch, the operator's `largest_fit_first` rule reorders the
eligible candidates: among those that fit the current free unfenced/unleased nodes, the largest
`node_cost` goes first so a multi-node reservation is placed while its nodes are together; a
candidate that does not fit is skipped, never partially placed, and smaller work proceeds. The
tier/weight/queue-age order is the tiebreak for equal reservations, with production before support;
support runs under the single support track cap. An item queued past `queue_starve_s` (default
900 s) is boosted ahead of larger non-starved work, so a stream of large reservations cannot pin it
forever. Merge jobs, asset acquisition cards and their repair cards are mechanical lanes that reserve no
nodes, so they keep their prefix. Asset cards are exempt from the spend hard stop, the production
track cap and stage caps, and count only toward the global `max_parallel_runs` cap; the scheduler
dispatches them in the mechanical prefix ahead of ordinary production/agent work. A zero stage cap
is an absolute operator stop for ordinary stage dispatch, `queued_no_run` forced turns and
merge-repair cards at that stage; only the mechanical merge-job and asset lanes keep their
stage-cap exemption, and positive or absent (`null`/unlimited) stage caps preserve the existing
forced-turn and repair exemptions. Beside those lanes, the PR reconcile pass observes GitHub's merge queue and, by default, queues
per-PR merge jobs instead of filling the queue itself. `[scheduler.merge_batch] enabled` defaults
true: merge jobs batch in `pipeline/merge_batch.py` (select eligible queued jobs including operator
Merge-button PRs, same origin only, sequentially rebase onto the predicted main in a throwaway
clone, gate the combined tree with bounded bisect, retain the original heads locally, push with
`--force-with-lease`, wait for checks, then enqueue in order with `--auto --match-head-commit`;
abort/ejection/expiry restores affected non-merged branches to their original heads with
`--force-with-lease` so peer commits do not leak); `batch_size=0` derives the cap
from GitHub's `maximumEntriesToMerge` and free slots (`scheduler.merge_queue_depth`, default 20).
`enabled=false` restores the legacy fill (`scheduler.merge_queue_fill`, default on), which enqueues
green, mergeable, owner-done factory PRs in one pass at most at depth minus visible entries and
pending arms. Both read membership/entries/configuration over GraphQL, skip observers for PRs
with live merge jobs (jobs own their queue events), fail closed on unreadable probes, and report
`queue_entries`/`queue_config` plus drain metrics from `GET /api/prs/reconcile`. Queue mode arms
with `--auto` and polls the queue probe; adaptive wait budget is depth × measured merge-group
duration (`depth*group*1.5 + group`), rebased on drift, ejections are classified and recovered
under bounded retries, and exhaustion opens a resolver case while leaving the PR open. The case
stays an active anomaly while the merge job owns it; retiring, dismissing or clearing it clears
the job's `queue_resolver_case` and re-queues a blocked job, and stale/`unavailable` markers no
longer stall reconcile or the wait sweep. Reconciled merges complete their batch, owner-ready
non-factory PRs route through the same merge jobs, and operator Merge-button jobs stay eligible
without the policy owner gate (draft/closed/unknown-owner/fork cases still skip fail-closed).
`asset` items (`kind=asset`, `source=maintenance`, stage `asset_acquisition`) are the acquisition
cards described above; `POST /api/items` defaults them to `asset_acquisition` and validates
`spec.asset` (download key/repo/revision, build requirements), defaulting `no_pr_reason`.
`merge_pr` items are the exception: the board's Merge button queues one and it runs in a lane of
its own that never consumes the support track or a stage cap (`merge_lane_cap` is an optional upper
bound; absent or null means unlimited, a positive integer caps with reason `at_merge_lane_limit`,
and 0 is refused), ranked ahead of agent work. Merge dispatch is single-flight: one `merge_pr` job
runs at a time, and other queued jobs wait without transitioning, with skip reason
`merge_in_flight`. Each merge takes the DB-backed `merge_lock` row twice — for PREPARE (resolve,
clone, rebase, gate, push) and for ADMIT (re-view, base check, `gh pr merge --match-head-commit`) —
and the CI wait in between holds no lock, but no competing merge job is dispatched to contend for
it. A merge lands only on the exact base the
local gate tested: the record carries `gated_base` (the base sha the tree was rebased onto), a base
that moves after the gate re-prepares (two attempts per round, three rounds, then a 60 s
deferral), a busy prepare defers with a 10 s backoff, a busy admit polls the lock for up to 120 s,
and admission refuses a base that no longer matches `gated_base`. The row records the holder
process (`pid:boot_id:starttime`): a live signature is
never displaced, a dead one (or an empty legacy row past its ten-minute TTL) is taken over with an
event, startup clears a dead or empty row, and a one-minute heartbeat renews each locked scope (a
failed start aborts that scope, no card). While a `merge_fix` card for the PR is still active (queued or running, or
parked in backlog/researching/authoring/verifying) the merge requeues itself with a five-minute
backoff and touches nothing, and after its own force-push it polls the PR's reported head up to
`HEAD_CONVERGE_S` (two minutes) before trusting the check rollup; a record that never confirms the
push blocks as tooling, naming both shas, and creates no card. A PR GitHub reports mergeable
(`MERGEABLE`, `CLEAN`/`BEHIND`) with a green rollup whose changed files are disjoint from the base's
since the merge base takes the no-rebase fast path: neither side may touch a coupled path (`mods/`,
`tools/`, `tests/`, `autofactory/`, `.github/`, root files), the gate runs on a local no-ff merge of
the head with the current base, the PR is re-read just before the merge, `origin/<base>` is re-read
too and must still equal the base the gate ran on (a move falls back to the rebase path, which
re-gates against the new tip), and `gh pr merge --merge
--match-head-commit <sha>` pins the gated head; any other guard failure falls back to the rebase
path and a merge refusal is tooling (no card). When the base branch's rules make GitHub
authoritative, the
wait is handed over instead: both a required merge queue and a required `gate` check arm with
`gh pr merge --merge --auto --match-head-commit <sha>`, `spec.merge.state` becomes `armed` (mode,
owner `github`, armed head, armed time) and the job polls once a minute; auto mode finishes on
merged, blocks on closed, and stops the arm (`--disable-auto`) and falls back on a moved head, a
dropped auto-merge request, a dirty/draft PR (or behind, auto mode only) or thirty minutes
without a merge (tooling, no card). Queue mode trusts the GraphQL queue probe, records
entered/ejected transitions and adaptive-budget rebases, recovers ejections by class (conflict
re-prepares; red opens a repair card; flake retries the same head without regating; exhausted
opens a resolver case and leaves the PR open), and dequeues on retirement. No required check, a probe error, a refused arm or a second auto-mode arm keeps the
synchronous path; a PR armed elsewhere blocks and is never adopted; retiring an armed job stops
its arm, the board shows an armed badge with its merge button disabled, and `gate.yml` carries
`merge_group:` so queue branches run the same gate. A merge that fails for a tooling
reason (gh schema, clone, git) blocks without
creating an agent item; only a genuine repair (conflict, red gate, red CI) creates one
`item-merge-fix-pr-<n>`, which pushes its repair onto the PR's own branch. Repair cards run under
the optional top-level `merge_repair` live lever (absent or `null` = unlimited, the shipped
default; a positive integer caps with skip reason `at_repair_limit`; `0` stops their starts): they
consume no support track or nonzero/null stage cap (an explicit zero cap on their own stage is
absolute and refuses the start with `at_stage_limit:<stage>`), stay bounded by
`max_parallel_runs`, rank after merges and before production (`support_dispatch=false` still stops
their agent work). Requesting a blocked
PR's merge again (the board's Retry merge button) re-queues that same job. A handler
must transition its item or return `deferred`; a scheduler pause set mid-turn stops the support retry
loop before another `omp` child, finishes the run `paused`, and requeues the item to the same stage;
`_settle` begins one bounded troubleshooting episode otherwise (evidence manifest → one triage turn →
retry, reassess, or escalate). `failure_triage` opens
only when triage escalates, a bound is exhausted, or triage itself fails; a raised handler exception
goes through the same troubleshooting path. A support turn that fails validation or cannot be applied
is retried in place twice with the exact error and prior payload injected; a persistent failure opens a
tier-3 `failure_triage` card carrying a structured diagnosis (what failed, real attempts, what it needs)
with exactly three answers: retry with an operator instruction, park, or retire. A resolver case
(`spec.resolver_case`, `resolver.py`) is the one path that keeps iterating instead: a tier-3 gate, a
stuck item, one repeated failure signature or one defect class failing several items opens a case, a
resolver turn pre-commits a changeset and a fresh reviewer in its own agent session votes on it from
the separate `resolver_review` role (a shared model is fine; a reused session is refused); any non-agree
vote, insufficient evidence, apply failure or tampered patch continues the conversation; there is no
turn-count allowance. Every turn is appended to
`<state>/resolver/<case>/conversation.jsonl` (two rows per exchange) and each turn is handed a
newest-first projection of it capped by the models page's `conversation_max_bytes` (default 262144,
floor 16384) plus every earlier patch under `.resolver/previous/`. Each turn also stages
`.resolver/bin/resolver-db` (`resolver_db.py`): bounded read-only JSON queries (`tables`,
`describe`, `item`, `gate`, `events`, `runs`, `case`, single-statement SELECT/EXPLAIN `query`)
against `.resolver/db-snapshot.db` opened immutable read-only, with writes, ATTACH, PRAGMA,
multi-statement SQL and non-snapshot paths refused in code; both stage prompts name it. The
case's own allowance is written
at creation from `[resolver] case_cost_usd`/`case_time_h` (10 USD/24 h); before each turn the recorded
spend and run time plus that turn's own step ceiling are compared against it, and a shortfall stops
the pair as `case_budget_exhausted` with one `resolver.stopped` event — a total failure the daily
page's System notices lists, while a turn-ceiling stop, a reviewer no-fix and a budget extension do
not appear. A resolver `no_fix` is a proposal: the reviewer answers it with no patch in front of it,
and only a reviewer `no_fix` retires the affected work (`resolver.no_fix` carries `by: reviewer`); a
reviewer `disagree` continues. Each turn's money and wall clock are its own step's per-turn ceilings
(the live budget document, else `[resolver]`), and only a turn that exhausts one of them opens the
tier-3 card — it is never re-queued first. The class `structural_change` (default off) can
auto-apply only an agreeing review; the reviewer's independence is enforced at spawn, where its
session id must differ from the resolver's. A force-majeure
termination (daemon restart/SIGTERM 143, host OOM, pool outage) is an interruption, not an attempt: it
is recorded under `support.interruptions`, never increments `retry_count`, never opens or escalates a
card, and the item requeues free at the same stage; the card shows interruptions apart from real
attempts, and the retry budget counts only real failures. Known-external preflight failures
(`environment_preflight`) are free the same way while their fix is pending. Owner decisions come from the support
`ask_owner` action: `failure_triage` with a `decision_kind` of `spend`/`external_access` or
`license_unlock` for a license, plus the question, why, options with cost/duration, the action taken
on approval and the structured `requirements` it names; the card's type and boundary are derived
from those requirement kinds (an escalation that labels itself `kind: spend` but lists a download or
a retry stays asset acquisition or failure triage and auto-resolves under its switch). Routine
pin/image work is planned, never asked. A pending owner card leads with
`cards.decision_rows()` — what the gate releases, why a human is needed (the boundary, or the recorded
`gate.auto_resolve_skipped` reason), the exact command/effect and cost, the risk of approving, the
consequence of declining, the expiry line and one item link; ids, field tables, history and the raw
payload sit behind one collapsed disclosure, and the TUI detail draws the same rows. Asset acquisition is deterministic `pipeline/asset.py` on the asset card: probe the head snapshot
first (ok → done), open the owner `asset_acquisition` gate on the **asset card** (autonomy may bypass
it at creation and records `asset.approval`), acquire, then verify before done. Downloads admit pool
bytes and run `hf download` on head; builds run `ContainerImageBuilder` (`autofactory/containerbuild.py`)
from the consumer's checkout/workspace — lease exactly one free node, build with the repo's documented
arm64 `docker build` line, push, make a new package public, prove it anonymously pullable, pin the
captured digest, and require the verified digest before done. Transient failures retry with
`retry_count`/`next_retry_at` up to `scheduler.max_retries`; exhaustion opens a technical
`failure_triage` gate on the asset card. Auth failures open `license_unlock` on the asset card. Owner
rejection retires the asset; the next consumer hook opens one deduped pending owner `failure_triage`
gate per live consumer with the root-cause text (asset key/card, rejected kind, rejection note) and
never recreates the card. Downloads reject unresolved identity (no 40-char revision) rather than
creating an unusable card. A build requirement without `package`/`dockerfile`/`tag` is refused with
those names, never guessed. Fleet reservations are not an owner decision: a multi-node
item (`node_cost > 1`, or `tp`/`pp` > 1) leases free nodes automatically when it reaches its boot,
with memory-risky shapes placed away from excluded nodes, and returns to `queued` with an
`insufficient_nodes` reason when no placement is free. An expired unlaunched lease is released and
re-created automatically; no approval or renewal card stands between an eligible item and idle
nodes. Performance-stage items that need more free nodes than
exist are skipped without head-of-line blocking; the same node check applies only to a support
`verifying` item that carries an explicit `spec.support.verification_boot`.

**Reservations and fences are first-class queue entries** (`reservations` table; `autofactory
fleet reserve` with node ids or `--node-cost`, `fleet fence`): an operator hold (created from the
CLI or the board forms) outranks every agent hold (an item's own claim); inside a class the order
is requested node count descending, then `requested_at` ascending, with the hold id as the final
tie-break — a total order, so no two holds tie. Both are greedy: a pending hold takes its **full
node set or nothing** the moment all of it is free, never preempts a live lease, and a later
(lower-ranked) hold or ordinary allocation may not take a node an earlier pending hold can still
use; the refusal names the hold and the node it waits on. A reservation is TTL-bounded and its
expiry releases its holds, keeping any lease a boot holds for the verified reaper; the scheduler
sweeps expiry every tick. A fence is permanent: a queued fence becomes a permanent production
fence the moment its whole node set is free, and a waiting fence never expires. `GET /api/fleet`
lists `reservations` (queued fences included, flagged `fence: true`) in rank order with
`priority_class` (`operator`/`agent`), `position`, `blocking_nodes`, and a bounded `blocked_reason`
(`blocked-by:<node>:<holder>`).

A fence can also book **gaps**, windows in which its nodes may be handed to queued work. The typed
workload record (kind, name, stop/start commands, gone/healthy evidence, optional port) is what the
sweep stops and restarts, and a gap cannot be created without one (`no-workload`). A sparkrun
record may leave `gone_check`/`healthy_check` blank: `gaps.sparkrun_checks` fills them with the
narrowest honest pair — `sparkrun status \| grep -qF -- <identity>` for health, and a gone
probe that exits 0 only when the sweep itself succeeded and the recipe is absent. The identity is
what the launch prints: a registry ref verbatim plus the space that ends its label
(`'@littlecedar/arm '`), or a staged path's trailing `/<name>.yaml`. The trailing space keeps
`@littlecedar/arm` off the `@littlecedar/arm2` line; an unreadable sweep never reads as gone, and neither probe proves which ranks serve it,
so a fence on a non-default cluster records its own `--cluster`/`-H` flags in both. A record that
also carries a `port` derives the endpoint pair instead — `curl -fsS --max-time 5
http://<first fence host>:<port>/v1/models` for health, and the same probe for gone, which prints
only when the endpoint answers. The endpoint is the evidence there because a keeper PID 1 keeps a
dead serve's container `Up` with `RestartCount=0`; no port recorded keeps the status pair byte for
byte.

The recorded name and commands are amendable in place: `PATCH /api/fences/<id>` takes only `name`,
`start_command`, `stop_command`, `gone_check`, `healthy_check` and `reason` (plus `actor`), refuses
every placement field (nodes, workload label, kind, purpose, release state) with the names it
refused, and appends an `edit` row to `fence_audit_log` carrying the fence id, the changed field
names and their before/after values — the hold, node set, workload kind and fence reason never
change, so a stale workload identity is corrected without the delete/recreate gap. The board's
per-fence "Edit recorded workload name, checks and commands" form and `fleet fence-edit <id>
[--name …] [--start-command …] [--stop-command …] [--gone-check …] [--healthy-check …] --reason …`
write the same route; `GET /api/fences` and `GET /api/fences/<id>` list and read fences directly.
Booking is
`fleet gap add --fence <id> --start ISO --end ISO [--days mon,tue --from HH:MM --to HH:MM --tz ZONE
--until ISO] --reason …` or the board's per-fence form; `fleet gap list` and `fleet gap cancel <id>
--reason …` (the board's gaps table cancels the same way). `POST /api/gaps` refuses fail-closed and
the refusal reason rides the 400 as `detail`; `DELETE /api/gaps/<id>` cancels. `GET /api/fleet`
carries `gaps` and the append-only `gap_audit_log`, so the board shows a fence's booked state, the
gaps table and the audit tail beside the lease list. The one-minute `gap-sweep` scheduled task runs
the lifecycle; the lease/placement rules above never open a fenced node outside an open gap. A
failed open is not retried inside its window unless the step never answered: a transport
interruption (`SSHResult.no_probe`, the ssh exit-255 class — e.g. a deploy restart killing the
in-flight command) is retried up to `MAX_TRANSPORT_RETRIES` (5) at `60 s x attempt` backoff, with
the attempt count and a `failed` audit row per attempt (the audit uniqueness exempts `failed`, so
each attested retry is visible); a real refusal (survivors, unprobeable node, unreadable status, a
non-zero stop/start, unhealthy) keeps the no-retry rule. A retry that succeeds opens the window and
the fence steps aside for the remaining time.

Before the fence steps aside, every fenced node must answer a live fleet probe
(`fleet.probe_node`), and the probe result — healthy or not — is persisted to the node row so the
fleet board shows what decided the open. An unreadable probe is a failed open and the fence keeps
protecting: an ssh `no_probe` (exit-255 class) is the retryable transport interruption above, while
a `docker ps` error or incomplete/empty probe output is a real refusal with no in-window retry. A
probe that reads the container list and only reports BeeGFS unavailable does not block the open.
Opening problems warn; only a serve restart that fails after the window opened is critical.

A reservation may carry `holder_item_id`: only that item's own allocations skip it, and every other
allocation is refused with `held for item <id>` plus the waiting nodes. `fleet reserve --for-item
ITEM` and the API's `holder_item_id` create a manual hold. A support boot that declares
`spec.support.verification_boot.exclusive: true` gets its window from the factory: before ranking,
each tick creates one reservation for the item (`pin_hosts` or its `node_cost` shape, TTL
`max(2 h, spec.budget.allowed_h)`), keeps the item `queued` with
`spec.support.reservation = {id, node_ids, waiting_on, expires_at}` while it waits, and dispatches
once the nodes are held. A pair releases after each leg and the reservation re-fills for the
second; completion, failure or TTL expiry releases it. No operator reserve/resume step remains
between submission and receipts.

Module map:

| Module | Responsibility |
|---|---|
| `models.py` | Pure domain layer: exception hierarchy, `str` enums, stage-transition table, frozen dataclasses (`Item`, `Gate`, `Lease`, `Receipt`, …) with `to_dict()` |
| `config.py` | Fail-closed TOML loader for `config.toml` + untracked `fleet.toml`; strict key allowlists, path-containment and host validation |
| `db.py` | `FactoryDB`: SQLite WAL schema + triggers, per-thread connections, `BEGIN IMMEDIATE` transactions/savepoints, CAS item updates, track-aware transitions and reassessment, gate/DAG/lease invariants, append-only `events` |
| `gates.py`, `autonomy.py` | Gate classification/delegation lifecycle; owner-gate autonomy: per-type and per-decision-class switch file, fail-closed resolver, audit events; the resolver composes with the spend budget as a suppress-only layer; the `structural_change` class |
| `resolver.py` | Iterating resolver for anomalies the triage loop cannot fix: daemon-computed anomaly keys, one support-track case item, resolver + independent reviewer turns, changeset validation and diff caps, apply through the PR/merge lane, deploy-gated closure, budget exhaustion as the only owner card |
| `roles.py` | Live per-worker model slots: `<state_dir>/omp-roles.json` choices only (atomic write, mtime/size guard, last-good on a malformed file), the 13-worker roster with a guard test, strict validation, the six-layer resolution order, and a 12-hour `omp` slot catalog with refresh. `config.toml` stays the baseline; the reviewer resolves like any step, because independence is a separate session, not a separate model |
| `spend.py` | Spend budget: the brake keys' validation, windowed measured/committed spend, scope limits, node-hours, projection, inline-SVG geometry, explicit transcript backfill |
| `budgets.py` | The one live budget document (`budget.json`): seeding from config and the legacy files, strict validation, `{value, source}` resolution (card → stream → factory; step → stream → factory), atomic writes with a push-down, and the one-time card migration |
| `budgetpage.py` | The row model every budget surface renders: four sections (every card, per stream, per step, this window) of `{field, label, value, effective, source, kind}` rows, plus the form-to-document round trip |
| `watch/*` | Headless watch: the run evidence ladder (`quiet`/`unresolvable` first-class, `stalled` past the 150 s boot-silence band, `dead` from a sighted container's two absent scans or the node's own earlyoom SIGTERM, and `never_appeared` as a warn once an unseen run passes `[watch] absence_grace_s`), the log reader (`logs.py`), twenty pure detectors over a snapshot (sixteen board, four log; three inert configuration notices), four allowlisted repairs with refusals, one bounded `watch` decision turn per repairable finding (strict answer validation, per-decision and per-pass money/time bounds), and a pass handler that dedupes by key, closes stopped evidence, repairs or decides inside the list, and escalates one resolver pair per key; schema v16 `watch_findings`, `stage='watch'`/`run_kind='watch'` money rows, 300 s scheduled task, `autofactory watch run\|findings\|escalate`, `/api/watch`, the Watch page and `sessions/watch/latest.json` |
| `discovery_sources.py` | Operator-curated Discovery leads (URLs, search terms) in `<state_dir>/discovery-sources.json`: validation, dedupe, 50-entry cap, atomic writes, `discovery.sources_updated` audit; read fresh by every sweep and the board |
| `recipe_index.py` | Discovery dedupe against the tracked tree: scans `recipes/**` and `attic/**` into model/served/family identities and ranks candidate matches (shipped before archived) |
| `discovery_screen.py` | Deterministic pre-queue screen: reason codes `already_published`, `in_pipeline`, `ring_topology`, `exceeds_tp6`, `superseded_by`, `supersede_required`, `deprecated_attic`; the per-candidate `screen_report` rides the sweep result and `discovery.finished` payload |
| `gaps.py` | Pure gap logic: one-time and weekday recurrence (cross-midnight, documented `fold=0` DST policy), the lift rule, missed-window detection, and fail-closed validation of a gap and of the fence workload record with named refusal reasons |
| `scheduler.py` | Pull-based priority ranking and `tick` dispatch for production and support; gate and node-fit enforcement; support starvation budget; deploy-fence refusal; exception → `unknown_exception` catch-all; the two pre-fence discovery intake passes, each reading its live policy from the store and stamping `stage_state` |
| `stagepolicy.py`, `trackpolicy.py`, `intake.py`, `repin_ingest.py` | The live stage-policy store (`<state_dir>/stage-policies.json`), its strict document parser and the code defaults; `intake_new` promotion with screening refusals; `intake_repin` promotion with the recorded-evidence gates |
| `scheduled.py`, `deploycheck.py`, `gc.py`, `reclaim.py`, `reposync.py` | In-daemon named periodic work: `scheduled_tasks` rows, atomic claims with live-signature protection, a shared worker plus dedicated workers for the deploy check, fence/gap guard, and watch, with timeout and interval backoff; the seeded ten-minute `deploy-check` (raises/clears the deploy-pending marker), `discovery` (the Discovery track's scout stage — the sole sweep driver; its two intake stages are tick-driven and have no rows) and `gc-sweep` (board dismissal + digest-gated receipt retention + superseded-pin reclamation) handlers, the one-minute `gap-sweep` (opens due gap windows and closes them, carrying the workload stop/start), the daily `recipe-updates` census, and the `repo_sync` clone heal (branch restore + `--ff-only` only) |
| `runtime.py` | Composition root: pool, production and support stage handlers, `_settle` invariant, discovery sweep landing/maintenance and live discovery stream events, startup recovery/reclaim |
| `api.py`, `webdjango/` | Stateless router (`FactoryAPI.handle`) + Django ASGI views (JSON, 2 SSE streams, board/templates) and the `LifespanApp` wrapper that starts the daemon loops |
| `cli.py` | argparse CLI; thin stdlib `urllib` HTTP client (only `serve` runs in-process) |
| `tui.py` | Optional Textual queue viewer (`autofactory tui`, `tui` extra): one grouped queue table plus modal detail, log-tail, live-cap and receipt-log screens. A log tail follows only while its view sits at the end (one `f` press re-follows), and a re-rendered table keeps the cursor row |
| `receiptlog.py` | Receipt artifacts for the viewer: the receipt index (newest heartbeat first) and a byte-offset reader for `<receipt>/run.log`; the verdict is `tools/run-log-state.py`'s own rule, loaded as a module (the index shows `?` in a checkout without the tool) |
| `logs.py` | Daemon log file setup (rotating `<state_dir>/logs/autofactoryd.log` + stderr), bounded tail, incremental follower for the SSE log stream |
| `executor.py` | Arm execution: recipe metadata parse, shared-mod rewrite, tar bundle staging, preflight, detached `setsid sparkrun run`, watchdog readiness, log harvest, verified teardown (bounded re-assert of task containers, API port, run-dir holders) |
| `fleet.py`, `ssh.py`, `watchdog.py`, `leases.py`, `guardrails.py` | SSH transport with `no_probe` isolation; fleet probes, claims, BeeGFS checks; boot watchdog; lease placement/fences and the reservation priority queue; `.30` waiver proof |
| `workspace.py` | Disposable clone, `sparkrun recipe validate --json` + `run -n`, hygiene scan, commit/push, `gh` PR management |
| `omp_runner.py` | Stage-scoped `omp -p --mode=json` invocation with tool allowlists, cost/time caps, incremental transcript writes, schema validation, and the kind-labelled progress rendering every log consumer shares |
| `logdaemon.py`, `logwire.py` | Loopback logging daemon: channels/keys, boot (`launch.log`/`serve.log`) → job (`sparkrun logs`) source switch, bounded backlog, stdlib RFC 6455 WebSocket fan-out; owns all long-lived SSH tails. Each run channel persists `receipt_dir/run.log` with per-source byte offsets, a `run.heartbeat.jsonl` timer frame (fleet-probe node verdict, container/serve state, serve-child io counters, rotation count, terminal frame) and a `run.log.owner` claim; reconnects resume at the offset |
| `support_context.py` | The bounded digest every support turn reads: the item's own stage runs newest-first (four verbatim, older ones one line each), up to three finished items sharing its derived failure signature, and the 20 000-char drop loop. Deterministic: DB order and `sort_keys`, no clock |
| `pipeline/*` | Stage implementations: `discovery` (lands candidates held at `intake_new`/`intake_repin`), `fit`, `preprod`, `perf`, `inclusion`; `support` runs backlog/researching/authoring/verifying, records evidence in `spec.support`, and leases nodes only for an explicit verification boot; `updates` runs the census tool, one bounded review turn and the landing into Discovery (key/attic/repin/quant dedupe) |
| `benchmarks/*` | Throughput (decode-only), eval-suite axes, pooling/decision/media ladders, field-verified receipts |
| `web/static/*` | Zero-npm Web UI: activity feed + live drawer tails (`live-view.js`), single source→work→**Shipped** work DAG (`source:*` nodes, `blocker` edges, state/origin/critical path on each card, readiness (`blocked`/`ready`/`shippable`) stripes, card controls, ctrl+wheel zoom, drag pan, Fit/100% controls) laid out by the vendored Dagr `layout()` with ranks wrapped into five-row bands in `board-dagr.js` (`?graph=classic` or a throw falls back to `graph.js`), the 7-day Shipped retention board, enqueue with track selector, lane form, discovery log, SSE client |

Key invariants and traps:

- Discovery is a three-stage track (`Track.DISCOVERY`): `scout` is run-only (no item holds it,
  like `watch`), and two holding stages `intake_new` (model/runtime/combo) and `intake_repin`
  (repin) hold landed cards at `queued`. The scheduler never dispatches a holding stage; a card
  leaves only by a declared cross-track edge to production `fit_assessment` (`CROSS_TRACK_TRANSITIONS`),
  either by an operator's accept on the Discovery page (`POST /api/items/{id}/promote` /
  `queue promote`) or by the stage's intake policy; reject (`POST /api/items/{id}/cancel`) retires
  it. Discovery candidates are not gates and never enter the Approval Inbox, and the Work DAG
  shows them under the Discovery source. `db.create_item()` defaults to `backlog`; API-created
  items default to `fit_assessment`. The page draws the candidate cards first, above the run
  control and the lead list, and a card's accept/reject posts this endpoint with
  `Accept: application/json` and settles the card in place (scroll and focus kept, both count
  pills decremented, a refusal shown in the card or the gate drawer); the same form without script
  still submits and redirects. A card waiting in a holding stage shows the intake decision it
  carries (`spec.intake`: `Intake: waiting — <reason>`).
- The two intake stages are tick-driven, not scheduled tasks, and their live settings are one
  operator document: `<state_dir>/stage-policies.json` (`stagepolicy.StagePolicyStore`, the
  `RolesStore` pattern — mtime/size guard, atomic write, a malformed file keeps the last good
  document and refuses writes; `stage_policies.updated` audit). `intake_new` ships disabled with
  `min_interval_s = 300`, 1 per pass, 8 per UTC day, 8 in flight, 1 h minimum age and kinds
  model/runtime/combo; `intake_repin` ships enabled, every tick, with `0 = unbounded` ceilings.
  The autonomy class seeds `intake_repin.enabled` once, at first store creation, then is
  audit-only. `GET`/`PUT /api/discovery/track` is the one API: GET returns the three stages (the
  scout from its scheduled row, the intake stages from the store plus `stage_state`) with queue
  depth, the last outcome/detail and the screening-refusal log; PUT takes `{stage, policy}` and
  refuses `scout` with a pointer at `POST /api/scheduled-tasks/update`. The Discovery page's
  track panel, the TUI's `d` screen and `autofactory track show|set` all use that API; the scout's
  schedule stays the `discovery` scheduled row (Scheduled page / `autofactory scheduled set`).
- A screening refusal is terminal: the intake pass logs `discovery_refusals` (keyed by the same
  subject key the sweep dedupes on), emits `discovery.screened_out`, deletes the card, and the
  sweep/census known set plus `screen_candidate(refused=...)` return it as `previously_refused`
  so an identical card is never offered again. The Discovery page's track panel lists the
  screened-out count and the last refused keys.
- `[scheduler.intake]` is legacy: config still parses it into `SchedulerConfig.legacy_intake`
  (one release only), and a startup step before the scheduler is built splits it by kind into the
  store (`intake_new` for model/runtime/combo, `intake_repin` for repin; its `enabled` applies
  only to the stages its kinds selected), audits `stage_policies.migrated`, removes the section
  from `config.toml` (backup + atomic line surgery) and writes
  `<state_dir>/stage-policies.migrated.json`. The live scheduler never reads the table.
- The Discovery page carries an operator-curated lead list (`<state_dir>/discovery-sources.json`,
  `GET/POST/DELETE /api/discovery/sources`, audited `discovery.sources_updated`). Every sweep adds the
  values as a `sources {urls, queries}` block in the stage input: read each URL and run each query
  within the 12-tool budget, look beyond only if budget remains. A malformed file fails the sweep
  before any `omp` turn and is never overwritten by an add; an empty list leaves the stage input
  unchanged.
- A queued Discovery card can request one bounded agent review from the card button or
  `autofactory review <item-id>` (`POST /api/items/<id>/review`, optional context up to 2000 chars;
  `GET /api/status` carries `review_ready`, false when the daemon has no runner). The turn is the
  `discovery_review` stage — a stage no item ever holds and the scheduler never dispatches — capped
  at $0.50 / 600 s on model role `@task` with `read`/`grep`/`find`/`web_search` only; it cannot
  write. The click stamps a claim on `spec.review_request` by CAS before the turn starts, and while
  that claim says `running` and is younger than the stage's time cap plus five minutes a second
  click is refused: one click is one turn, and a killed daemon cannot wedge a card forever.
- A review verdict is `rejected` (the card retires in the same step, with a cited reason) or
  `accepted` (rewrites exactly `rationale`, `existing_recipe` and `why_not_duplicate` under guards:
  non-empty rationale, the prose hygiene scan on each field, `existing_recipe` must be a scanned
  live arm, and the two fields are non-empty together; one CAS write keeps every other key and lands
  `before`/`after` plus the cited evidence on the item's `discovery.review_applied` event). A failed
  turn or a refused guard leaves the card untouched, records `discovery.review_failed` and counts;
  at three failures the error says decide manually and the card stays where it is. The orphan sweep
  skips Discovery runs because a review runs while its card stays queued, and the claim TTL frees
  the card. Manual only: nothing schedules a review, and editing a card never re-runs one.
- Operator Axe (`POST /api/items/<id>/kill`, reason required) retires any live card
  without deleting rows or receipts and records `item.axe`; retirement is allowed from
  `troubleshooting` and voids pending gates. Only a discovery-sourced holding card
  (`intake.is_discovery_hold`) goes through `intake.decline`, recording
  `discovery_refusals` keyed by the candidate identity with `operator_declined`,
  `discovery.operator_declined`, and `item.intake_retired` so a later sweep refuses it
  as `previously_refused`; non-discovery holding cards reuse the normal retire flow. An
  active recorded-boot lease tied to the item or its runs is stopped with
  `watch.repairs.stop_run_boot`; the lease releases only when the stop verifies clean,
  else it stays for orphan-lease repair and the kill returns a warning. A manual
  item-linked lease with no recorded boot stays held and returns a Fleet-release
  warning. `POST /api/leases/<id>/kill` applies the same verified stop-boot rule to
  leases with `launch_meta`, records `stop_boot` when an unclean stop stays held (and
  `stop_boot_release` when clean), uses the existing release for manual leases, and
  refuses fences (use unfence). The board's Work DAG, item detail, Discovery page, and
  fleet lease cards carry the Axe forms.
- Support authoring `requires` entries create dependency-linked asset cards instead of recording
  phantom acquisitions or a false `asset.acquired` event: `download` entries carry `model_repo` and
  `model_revision` (or resolve from the verified recipe, else schema/stage error); executable
  `build` entries keep `package`/`dockerfile`/`tag`/`recipe_path` validation. The item reaches
  `verifying` queued, held there by its asset dependencies until the cards complete. Legacy
  `spec.support.asset_acquisitions` rows stay inert; only old approved build gates still materialize.
- `source` is set at creation (`discovery`/`operator`/`maintenance`) and changed only by
  `reassess_item`, which may correct it and records an `item.reassessed` event.
- Reaching `done` stamps `shipped_at` and moves the card to the Shipped page (7-day retention;
  `GET /api/shipped`); reaching `retired` leaves the board without appearing on Shipped, and leaving
  `done` clears `shipped_at`.
- Terminal (`done`/`retired`) items are excluded from the Work DAG; leaf cards drain into the single
  `drain:shipped` node.
- The scheduler dispatches production items and support items at
  backlog/researching/authoring/verifying; with `support_dispatch` false the support track keeps only
  merge jobs (`merge_pr`), so a merge still dispatches. Support work still accepts operator
  `advance`/`reassess` requests (`POST /api/items/{id}/{advance,reassess}`); an operator decision gate
  returns the item to its stage on approval. Owner-decision rows are surfaced as `failure_triage` gates
  with `decision_kind` and options rather than silently blocking.
- `track` is set at creation and changed only by `reassess_item`, which validates the new
  track/stage/status pair, bypasses gate blocking, and records an `item.reassessed` event.
- Gate blocking is enforced inside `FactoryDB.transition_item`, not only in the scheduler. At most one
  unresolved gate per `(item, gate_type)`; gates cannot reference gates or join dependencies.
- Dependency rows are immutable and acyclic (SQL trigger + Python pre-check); change an edge by
  delete + re-insert.
- SQLite: thread-local connections (`check_same_thread=True`), `BEGIN IMMEDIATE` writer
  serialization, `busy_timeout=5000`, WAL mandatory. Never hold a transaction across long stage work.
- Leases fail closed: an expired lease stays held until `reap_and_expire_stale_leases` proves a clean
  reap on every node; `perf` releases only on `teardown_clean`, which is a bounded re-assert of the
  task's containers, the API port and the run-dir holders (survivors are named in the run detail).
- `no_probe` (SSH/exec failure) is a third state — never evidence of death or cleanliness.
- Lane runners are selected by what the boot can actually be measured on, and a surface
  mismatch is reported on the first request: `benchmarks/decision.py` speaks
  `/v1/systemone` (a chat POST is refused 501 by every decision arm), probes once, and a
  failure names the URL, status and body with no cells; `oom_verdict=unknown` measures only a
  runtime declared to have no OOM attribution source (`llamacpp`), and only with the executor's
  note persisted as `oom_no_source_reason`; a runtime that can attribute OOM (`vllm`/`sglang`, or
  an empty/undeclared runtime) must reach `clean`, while `earlyoom-terminated` / `cgroup-oom` fail
  for every runtime.
- The head node has no repo checkout: the literal token `sparkrun-recipe-registry` is forbidden in
  remote paths/commands, and launches use the staged recipe path, never `@littlecedar` refs.
- `executor.execute()` aborts via an internal exception so the `finally` teardown always runs; adding
  an early `return` inside the `try` skips result construction and harvest accounting.
- The perf media runner resolves a real task per recipe runtime (`plan_media_task` in
  `benchmarks/media.py`): the ladder probes the lane's script `POST /generate`, then the
  OpenAI speech/images/chat-vision surfaces, records `task_surface` in the receipt, and
  raises `MediaTaskUnavailable` for a runtime it has no media task for — which is why the
  stage never calls it for one: `perf.measured_lane_kind` measures a media-lane arm on a
  runtime without a media runner (llama.cpp today) with the text ladder, recording
  `throughput.media_task.skipped` and the lane's quality exemption. A served model whose
  id names a known class takes its own shape instead of the generic image probe: `svg` → the
  checkpoint's image-to-SVG form (the 2048x2048 `svg-probe-2048.png` fixture plus the
  README's `<image> SVG:` prompt), validated as well-formed SVG — a complete `<svg>…</svg>`
  or a reply that continues a prefilled opener, reconstructed and XML-parsed; the task
  returns the SVG document itself (never the chat envelope) and the plan carries
  `expected_format="svg"` so the smoke sample is format-checked; `paddleocr` → an image with
  rendered glyphs, requiring the transcribed string (an empty message and a reasoning-only
  reply are distinct faults). The text-to-SVG chat shape stays available for models that
  emit a complete `<svg>`. Every task carries a hard `MEDIA_TASK_TIMEOUT_S` deadline;
  nothing passes an empty artifact.
- `FactoryAPI.handle` maps only its listed exceptions to HTTP statuses; an uncaught type drops the
  connection without a JSON body.

## Key Directories

| Path | Contents |
|---|---|
| `autofactory/` | The package (flat modules plus `pipeline/`, `benchmarks/`, `prompts/`, `web/static/`) |
| `tests/` | stdlib `unittest` modules + `support.py` shared fakes; runnable offline |
| `bin/autofactory` | Production entry point: POSIX-sh shim that sets `PYTHONPATH` and execs `${AUTOFACTORY_PYTHON:-python3} -B -m autofactory.cli` |
| `bin/autofactory-admin` | Django management shim (migrate/createsuperuser/uvicorn sidecar); no `manage.py` exists |
| `docs/` | `ARCHITECTURE.md` (authoritative contracts), `OPERATIONS.md` (config + systemd runbook), `CUTOVER.md`, `LEGACY-SYSTEM.md`, `LESSONS-LEARNED.md` |
| `systemd/autofactory.service` | User unit: venv interpreter via `AUTOFACTORY_PYTHON`, `autofactory-admin migrate` prestart, then `bin/autofactory serve` from the repo root |
| `pyproject.toml`, `uv.lock` | Non-package uv project (`package = false`), core `dependencies = []`, `web` extra for the daemon transport, `tui` extra (pinned `textual`) for the console viewer |

## Stage payload contracts

`pipeline/*.py` is the only definition of what a payload field does; the stage prompt is a summary.
When they disagree, the code wins. Use this table instead of reading the pipeline source.

| Stage | Payload field | Applied by | Effect |
|---|---|---|---|
| backlog | `action: dispatch` | `support.py:_apply_backlog` | stores `plan` and `acceptance`, requeues the item to `next_stage` |
| backlog | `action: retry_source` (delegated tier 1) | `_apply_backlog` | approves the source gate and retires this card |
| backlog | `action: ask_owner` or `escalation` | `_apply_backlog` | opens one owner card; the item or its source gate waits |
| researching | `findings`, `sources`, `conclusion` | `support.py:_apply_research` | stores the research record, requeues to `next_stage` |
| authoring | `paths` | `support.py:_apply_authoring` | commits uncommitted edits to those paths, pushes, opens or updates the PR |
| authoring | `request_boot` + `verification_recipe` | `_apply_authoring` | records a verification boot for the verifying turn |
| authoring | `requires[kind=deploy]` | `_apply_authoring` | records the wait; the item resumes after the next daemon start |
| verifying | `verdict: pass` | `support.py:_apply_verifying` | stamps the item done; a delegated pass must carry `gate_outcome` |
| verifying (repair) | `verdict: pass` | `_apply_verifying` → `merge.py:repair_effectiveness` | requires an OPEN PR, a head moved from `merge_fix.head_sha`, and green checks |
| preprod | `recipe_path` (+ `mod_paths`) | `preprod.py` | stages the card's `repin.pin` as a workspace-only `zz-<stem>-retest.yaml` probe (original untouched, `spec.retest` recorded), validates and commits the probe, then queues `performance_assessment`; a pin line that cannot be placed fails `repin-pin-not-applied` |
| performance_assessment | one measured receipt per boot | `perf.py` | records the booted recipe's own pin (`image_digest`/`model_revision`); every lane runs a cold pass, fixed explicit preheat, then warm pass on the same boot and stores both under `throughput.working_conditions` (warm mirrored as primary) with order/cache/row-cache/telemetry context; receipts missing the warm pass or carrying the wrong order are unmeasured; for a re-pin chat arm boots an ABBA pair (candidate, baseline, baseline, candidate) on the same lease and stamps `throughput.paired_baseline` (`design=abba`, `tolerance_pct`), with quality bands taken from the baseline's own scores |

Merge-repair items (`item.spec.merge_fix`) are the exception to "the daemon commits": the agent
rebases, commits and force-pushes the PR's own branch itself.

## Factory state queries

The live store is `~/.local/share/autofactory/factory.db`, read-only. Use the `read` tool, not
`sqlite3` in bash:

- `read ~/.local/share/autofactory/factory.db` lists the tables and row counts.
- `read ~/.local/share/autofactory/factory.db:items:<item-id>` returns one item row; long JSON
  columns are elided.
- `read ~/.local/share/autofactory/factory.db:items?limit=1` returns one row with every column.
- One item's runs:
  `read ~/.local/share/autofactory/factory.db?q=SELECT%20id,stage,status,error_class,error_detail%20FROM%20stage_runs%20WHERE%20item_id%3D'<item-id>'%20ORDER%20BY%20started_at`
- `read ~/.local/share/autofactory/factory.db:items?where=model_repo%3D'org%2Frepo'` finds items
  by model.
- One item's gates: `read ~/.local/share/autofactory/factory.db:gates?where=item_id%3D'<item-id>'`
- One item's events:
  `read ~/.local/share/autofactory/factory.db:events?where=entity_id%3D'<item-id>'&limit=20`
- One item's receipts:
  `read ~/.local/share/autofactory/factory.db:receipts?where=item_id%3D'<item-id>'`

Key columns: `items(id, track, source, kind, title, model_repo, model_revision, runtime_name,
target_lane, recipe_path, node_cost, tp, pp, memory_risky, license_status, priority_tier, estimate_h,
stage, status, retry_count, last_error_sig, next_retry_at, pr_branch, pr_url, spec_json, fit_json,
inclusion_json, version, created_at, updated_at, shipped_at)`;
`stage_runs(id, item_id, stage, attempt, runner_kind, run_kind, status, started_at, finished_at,
cost_usd, tokens_in, tokens_out, output_json, log_path, error_class, error_detail)`;
`gates(id, item_id, gate_type, status, summary, details_json, requested_at, resolved_at, resolved_by,
decision_note)`; `events(id, ts, entity_type, entity_id, event_type, actor, payload_json)`;
`receipts(id, item_id, stage_run_id, recipe_path, hosts_json, sparkrun_task_id, image_digest,
model_revision, ttr_s, boot_verdict, oom_verdict, measured, throughput_json, quality_json,
metrics_status_json, serve_logs_json, receipt_dir, created_at)`;
`reclaims(id, item_id, gate_id, recipe_path, kind, old_value, old_ref, new_value, ship_at,
reclaim_state, node_id, freed_bytes, command, error, created_at, updated_at)`.

## Bash is policy-checked

When the host omp policy intercepts `grep`, `cat`/`head`/`tail`, `sed -i` or shell redirection,
the call is refused and costs a turn. Use `grep`, `read`, `edit` and `write` directly; keep
`bash` for git, docker, sparkrun, curl and python one-liners.

## Development Commands

From `autofactory/`:

```bash
# Full suite with the Django transport tests (offline; the production gate)
uv run --project . --frozen --extra web python -B -m unittest discover -s tests -t .
# Stdlib-only fallback: the same suite with test_webdjango.py skipped
python3 -B -m unittest discover -s tests -t .

# One module
uv run --project . --frozen --extra web python -B -m unittest tests.test_webdjango

# Django checks on the web extra (schema is created by the shim's migrate)
DJANGO_SETTINGS_MODULE=autofactory.webdjango.settings uv run --frozen --extra web python -m django check

# From the repo root (canonical form in docs/ARCHITECTURE.md)
uv run --project autofactory --frozen --extra web python -B -m unittest discover -s autofactory/tests -t autofactory
```

Runtime and operator commands:

```bash
uv sync --project . --extra web          # the daemon venv; bin/autofactory-admin migrate is the first run
bin/autofactory-admin migrate --database=default
./bin/autofactory serve                 # daemon; needs ~/.config/autofactory/{config,fleet}.toml
./bin/autofactory status                # CLI is a pure HTTP client to autofactoryd
./bin/autofactory gates list --status pending
./bin/autofactory autonomy              # every autonomy row with effective value and holdings
./bin/autofactory autonomy set class:licence on   # same setter as the web switch
./bin/autofactory logs --lines 200       # daemon log tail
./bin/autofactory logs --follow          # live daemon log stream
./bin/autofactory fleet status
./bin/autofactory queue add --help      # queue list|add|show|priority|retry|park|cancel|promote, deps add|rm
./bin/autofactory discover              # streams sweep progress until the run finishes
./bin/autofactory gc run --dry-run      # reclaim candidates, reference scan, estimated bytes
./bin/autofactory export --format md    # snapshot; never committed to git

cp systemd/autofactory.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now autofactory.service

# Rollback to the last stdlib transport (F0); factory.db needs no migration back
git switch --detach autofactory-stdlib-f0 && systemctl --user restart autofactory.service
```

The daemon runs from the shared worktree, so a restart (including a machine reboot) loads whatever
is on disk: before deploying, `HEAD` must equal the landed commit and `git status --porcelain` must be
empty for daemon-relevant paths. `GET /api/status`, `GET /api/health`, and `autofactory health` carry a
`worktree` block (path, short HEAD, dirty/tracked/untracked counts, first 10 paths), and the health
banner warns `running from a worktree with N tracked uncommitted file(s)` when tracked files are
modified; untracked files alone are reported in the block, never flagged as unhealthy. The warning
never refuses startup and never pauses the scheduler.

There is no build, lint, format, or npm step; `gate.yml`'s autofactory job (with the `web` extra,
Django checks, and the stdlib fallback) is the CI gate.
`bin/autofactory` forwards args to `autofactory.cli`; `status --watch` streams SSE and `discover` follows
the triggered run live over the same event stream.
Served assets are frozen when the daemon starts (`DEBUG=False`: WhiteNoise caches static headers,
Django caches templates), so editing `web/static/*` or `templates/*` requires
`systemctl --user restart autofactory.service` — otherwise browsers get the stale file, or a truncated
one when its size changed.

## Code Conventions & Common Patterns

- **Stdlib core + `web` extra only.** Core modules stay importable without third-party packages
  (`sqlite3`, `tomllib`, `unittest` cover everything); the daemon transport may use exactly
  `django==6.1.4`, `uvicorn`, `whitenoise` from the optional extra. New config keys require extending
  the `_*_KEYS` frozensets in `config.py`; unknown keys are a hard load failure.
- **Typed frozen data.** Domain/result types are `@dataclass(frozen=True)` with `to_dict()`; enums are
  `class X(str, Enum)` persisted as TEXT with SQL `CHECK`s. Mutable state lives only in SQLite.
- **Two error styles.** Exceptions for invariants and state-machine violations (hierarchy in
  `models.py`, mapped to HTTP 400/404/409 in `api.py`); result dataclasses (`ok`, `error`, `deferred`)
  for expected stage failures.
- **DB access.** Public `FactoryDB` methods own their transaction (`with self.transaction()` =
  `BEGIN IMMEDIATE` + savepoints); every mutation appends an `events` row; JSON payloads live in
  `*_json` TEXT columns; items use optimistic concurrency (`version` CAS).
- **Threads, not asyncio.** `ThreadPoolExecutor` for stage work, daemon threads for HTTP/scheduler/
  probe loops, `threading.local()` for SQLite connections. Share the `FactoryDB` object, never a raw
  connection.
- **Injection seams for tests.** `SSHTransport` is a Protocol; injectable `clock`, `sleep_fn`,
  `http_call`, `benchmark_runner`, `hf_inspector`, `guardrail_prover`, `fleet_prober`.
- **Subprocesses.** `subprocess.run([...], capture_output=True, text=True, check=False)` then explicit
  rc handling; `shlex.quote` everything composed into a remote shell string.
- **Naming.** Lowercase modules, `_private` helpers, `UPPER_SNAKE` constants, `<Stage>Result` result
  objects; one `README`-style doc per topic lives in `docs/`.
- **Safety encoded in code.** Remote paths validated (repo token forbidden), tar extraction blocks
  traversal, DB dir 0700 / file 0600, `GIT_INDEX_FILE` stripped from git child env.

## Versioning & Releases

- **Single source of truth.** `pyproject.toml` `[project] version` is the only
  place a version is written. `autofactory/__init__.py` reads it with `tomllib`
  at import, so `autofactory.__version__` cannot drift; `uv.lock` records the
  same value and is refreshed with `uv lock`. Never hardcode `__version__`.
- **SemVer reach.** The public surface is the HTTP API (routes, payloads, SSE),
  the CLI (verbs, flags, exit codes, JSON), the board URL and query contract,
  the `config.toml`/`fleet.toml` schema, and `factory.db` compatibility. While
  0.y.z, breaking changes and additive changes are MINOR; fixes are PATCH.
  From 1.0.0, breaking changes are MAJOR. `db.py` `SCHEMA_VERSION` is the
  database counter, not the package version.
- **Release.** Move the `Unreleased` entries in `CHANGELOG.md` under
  `## [X.Y.Z] - YYYY-MM-DD`, edit only `pyproject.toml`, run `uv lock`, commit
  `pyproject.toml`, `uv.lock`, and `CHANGELOG.md` with an explicit pathspec,
  then tag the commit `autofactory-vX.Y.Z`. Verify with
  `git describe --tags --exact-match HEAD`.
- `tests/test_version.py` checks the SemVer shape, the `uv.lock` entry, the
  release tag when CI builds one, and the CLI output.

## Important Files

- `bin/autofactory` — production entry point; `autofactory/cli.py` — `serve` wiring + HTTP client.
- `autofactory/runtime.py` — composition root and the `_settle` invariant.
- `autofactory/db.py` — schema, triggers, transactions, CAS; all state invariants.
- `autofactory/executor.py` — the SSH arm lifecycle (stage, preflight, launch, watchdog, teardown).
- `autofactory/config.py` — fail-closed config contract; `autofactory/models.py` — domain types.
- `autofactory/deploy.py` — the one update comparison (`update_pending`) and the deploy-pending
  marker/state contract shared by the scheduler, the scheduled deploy check, `autofactory deploy
  check|update` and `/api/status`; `bin/autofactory-deploy` is the only writer that clears it.
- `autofactory/scheduled.py` — scheduled-task model, handler registry, one-worker runner,
  timeout/backoff; `autofactory/deploycheck.py` — the hourly deployed-vs-origin handler;
  `autofactory/reposync.py` — the shared-clone restore + fast-forward handler.
- `autofactory/spend.py` — the spend ledger windows, budget document and its enforcement state.
- `autofactory/prompts/*.md` — stage contracts; output schemas are enforced by `omp_runner.py`.
- `docs/ARCHITECTURE.md` — authoritative module/gate/state contracts; read before structural changes.
- `APPMAP.md` — capability map (CLI, API, stages, pages, TUI, tools, config) with `path.py::symbol`
  anchors; regenerate its tables with `python3 tools/appmap.py --write`, verify with `--check`.
- `tests/support.py` — shared fakes (`FakeSSHTransport`, `FakeClock`, `MockOpenAIServer`,
  `make_test_fleet_config`).

## Runtime/Tooling Preferences

- **Python ≥ 3.12; stdlib core, `web` extra for the daemon.** `uv` manages the project venv
  (`uv sync --project . --extra web`). The systemd unit runs `bin/autofactory` with `AUTOFACTORY_PYTHON`
  pointing at `autofactory/.venv/bin/python`; the CLI client still works on bare `python3`. Do not
  assume uv at runtime.
- **External binaries:** `omp` (v19.4.1+) on `PATH`, authenticated `gh`, and `sparkrun`
  `develop-next` alpha with matching builds on the
  workstation and head node so local validate/render matches cluster semantics.
- **Config** lives in `~/.config/autofactory/` (`AUTOFACTORY_CONFIG_DIR` overrides): `config.toml`
  (server, paths, omp budgets, scheduler, gates, resolver, budget, sparkrun, github) and
  `fleet.toml` (cluster + nodes). Both
  must stay outside the repo; `fleet.toml` carries cluster addresses and is never committed.
- **State** defaults to `~/.local/share/autofactory/` (`factory.db`, `workspaces/`, `receipts/`,
  `logs/`, `sessions/`, plus the live `budget.json`, `gate-autonomy.json`,
  `discovery-sources.json`, `scheduler-state.json`, `deploy-state.json`,
  `deploy-pending.json`, `omp-roles.json`, and `watch-suppressions.json` files) and must not live
  inside the repo. Never commit runtime state. `omp-roles.json` holds per-worker model-slot
  choices only (never resolved values); `config.toml` stays the baseline and
  `[watch.decisions]` bounds a watch decision turn and pass.
- Env vars read: `AUTOFACTORY_CONFIG_DIR`, `AUTOFACTORY_URL` (CLI, default `http://127.0.0.1:8420`),
  `AUTOFACTORY_PYTHON` (launcher interpreter), and for the transport `AUTOFACTORY_FACTORY_DB`,
  `AUTOFACTORY_ADMIN_DB`, `AUTOFACTORY_ALLOWED_HOSTS` (derived by `serve`), `AUTOFACTORY_ADMIN_SECRET`.

## Testing & QA

- Framework: stdlib `unittest`, discovered from `tests/` with the project root as top-level dir
  (`-t .`); every module ends with `unittest.main()`. No pytest, no coverage tooling, no skips except
  the Node-gated graph tests and `test_webdjango.py` when the `web` extra is absent (the CI gate
  installs it, so a skip there is a red flag, not coverage).
- **Negative-control mandate:** every safety, concurrency, and measurement invariant carries a test
  whose failure mode is proven to fail loudly (repo convention; e.g. gate bypass, lease overlap,
  cycle insertion, `no_probe` misclassification).
- `tests/support.py` provides in-process fakes: `FakeSSHTransport` (virtual SSH with real tar
  safety), `FakeClock`, `MockOpenAIServer`, `make_test_fleet_config` (RFC 5737 TEST-NET IPs only —
  never real hosts). Keep fixture addresses RFC 5737.
- Real processes only where the OS contract is the test: local `git`, generated shell stubs for
  `omp`/`sparkrun`/`gh`/`ssh`, and `setsid`/PGID kill behavior. `test_graph_visualization.py` and
  `test_dagr_board.py` drive `web/static/graph.js` and `board-dagr.js` through system `node` (skipped
  when absent).
- `test_e2e.py` is the only end-to-end test (all five stages with real DB/leases/API, fake SSH,
  stubbed executor). `pipeline/perf.py` is exercised end to end there; its pool gate has focused
  tests in `test_perf.py`, so a change to that gate needs both modules.
- A change is done when the full suite passes from `autofactory/`; no CI or linter will catch it for
  you.
