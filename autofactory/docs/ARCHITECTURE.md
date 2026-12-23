# `autofactory` Architecture and Module Contracts

## Overview

`autofactory/` is a greenfield, self-contained automated research and production factory for `sparkrun` recipes on Little Cedar Group's 6-node DGX Spark cluster (`WOPR`, nodes `.30`–`.35`). It carries zero runtime dependency on legacy `campaign/` or `tools/` scripts and zero Node.js/npm frontend build tooling. The core is Python 3.12+ stdlib only (`dependencies = []`); the daemon transport is the optional `web` extra (`django==6.1.4`, `uvicorn`, `whitenoise`), and every core module stays importable without it.

## Core Architectural Principles

1. **Single Workstation Control Plane (`autofactoryd`) + SSH to Head `.30`**: One daemon on `slopfarm` owns the SQLite WAL database, deterministic scheduler, HTTP/SSE API, Web UI, isolated git/PR publishing, and `omp` stage workers. Both workstation and head `.30` run matching `sparkrun` `develop-next` alpha builds, so local `sparkrun recipe validate --json` and `sparkrun run -n` validation match cluster launch semantics. All cluster operations execute deterministically over SSH through head `.30` (`--cluster WOPR`).
2. **Zero Head Repo Dependency**: Head `.30` is never assumed to hold an up-to-date repository checkout. Before every benchmark or arm64 container build, `executor.py` streams a self-contained per-run bundle from the workstation's isolated clone to `~/.local/share/autofactory-stage/<run-id>/` on head `.30` via `tar`-over-SSH, passes explicit staged file paths to `sparkrun`, harvests receipts and logs back to the workstation, and removes the remote staging directory in `try/finally`.
3. **Out-of-Tree ACID SQLite WAL State Store**: Operational state lives in `~/.local/share/autofactory/factory.db` (`PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`, `synchronous=FULL`). Zero operational state, lease files, or board ticks are written to git.
4. **First-Class Gate Isolation**: Human approval requests and failure escalations live in a dedicated `gates` table separate from `items` and `dependencies`. SQLite foreign keys, triggers, and partial unique indexes make recursive gates (`ask-permit-park-ask-*`), gate-on-gate dependencies, and bypassing pending or deferred gates structurally impossible.
5. **Stage-Scoped Stateless `omp` Workers**: Cognitive stages (`discovery`, `fit_assessment`, `pre_production`, `inclusion_assessment`) spawn bounded `omp -p --mode=json --no-context-files --no-extensions --no-skills --tools <allowlist> --max-cost <usd> --max-time <sec>` turns with compact stage prompts (`autofactory/prompts/*.md`) and strict typed JSON output validation. `performance_assessment` is 100% deterministic Python with zero LLM involvement.
6. **Isolated Disposable Clones + GitHub PRs**: Every repository edit occurs in `~/.local/share/autofactory/workspaces/<item-id>-<run-id>` created via `git clone --no-hardlinks` (never `git worktree add`, never mutating the operator's primary checkout). Validated changes push to `autofactory/<item-id>` and open or update GitHub PRs gated by `.github/workflows/gate.yml`.
7. **Fail-Closed Hardware & Configuration Safety**: Missing or malformed config, in-repo config/state paths, ambiguous SSH probes (`no_probe`), unreadable `sparkrun` claims, missing BeeGFS snapshots, expired-unreaped leases, or leftover containers refuse to proceed rather than guessing.

## Transport

`cli.py serve` builds one in-process ASGI object (`webdjango/asgi.py:create_application`) and runs it
on uvicorn at `[server].host:port` (default `127.0.0.1:8420`). There is no worker pre-fork: one process
owns one `FactoryRuntime`. Django 6.1 has no lifespan support, so a ~20-line `LifespanApp` wrapper
dispatches the `lifespan` scope and starts/stops the single `BackgroundLoops` set (scheduler
`autofactory-scheduler`, fleet prober `autofactory-prober`); `AppConfig.ready()` starts nothing.
Requests are sync Django views that call `FactoryAPI.handle` unchanged, so `api.py` stays the one
router and `db.py` the only write path. The two SSE streams are async views
(`/api/events` named frames + the default `message` tick; `/api/logs/stream` named `log` frames only).
Static files (`app.css`, `board-dagr.js`, `graph.js`, `live-view.js`, the Dagr vendor tree) are served
from finders with `WHITENOISE_USE_FINDERS=True` — no `collectstatic`, no `STATIC_ROOT`. CSRF is exempted
on the JSON API only; board form POSTs keep Django's CSRF check. `serve` derives `ALLOWED_HOSTS` from the
bind host plus loopback, pins `AUTOFACTORY_FACTORY_DB` to the config it opened, and passes
`timeout_graceful_shutdown=5` so an open SSE stream cannot hang a restart.

### Logging daemon (`logs-daemon`, `logdaemon.py`, `logwire.py`)

A separate stdlib-only process (`autofactory logs-daemon`, loopback `[logs].host/port`, default
`127.0.0.1:8422`, unit `systemd/autofactory-logs.service`) owns every long-lived SSH tail. It accepts
`POST /channels` with a sparkrun `job_id` (normal) or a boot extension `{run_id, remote_stage_dir,
node_ids}` and returns a channel id plus a 256-bit key (stored only as `sha256`, compared with
`hmac.compare_digest`; never logged or placed in URLs). Boot channels tail the head's
`<remote_stage_dir>/launch.log` and each rank's `/tmp/sparkrun_serve.log`; when the executor learns the
rank-0 task id it posts it to the same channel, the daemon stops the boot tailers and starts
`sparkrun logs <job_id> -f -a --tail 0` (capability-probed; unsupported flags degrade with
`sparkrun_flag_unsupported`), emitting a `source` frame. A transient job-stream `remote_error` sets
the channel `unreachable` and keeps retrying with capped backoff while the boot tailers, probes and
heartbeat frames stay alive; the boot tailers stop only once the job stream opens (or the channel
ends). `sparkrun` is used **read-only** through its
installed CLI; no sparkrun changes are part of this system. Consumers upgrade at
`GET /ws/<channel>?since=<seq>` (browser key in `Sec-WebSocket-Protocol: af.logs.v1, key.<token>`;
CLI/executor via `Authorization: Bearer`), receive JSON text frames (`hello`, `line`, `state`, `source`,
`warn`, `gap`, `end`), replay from a bounded backlog, and are closed `1013` when slow so they can resume
by sequence. The daemon only observes: it broadcasts a `fatal` state when a line matches the shared
`SERVE_FATAL_RE`, but the executor decides, stops the task, and records the failure.

**The run artifact.** Each channel persists the merged stream to `<receipt>/run.log` (the executor's
`log_path`), with `run.offsets.json` (per-source byte offsets), `run.heartbeat.jsonl` (one frame per
`[logs].heartbeat_s`, default 60 s) and `run.log.owner` (one tailer per receipt) beside it. A heartbeat
frame carries per-source bytes/lines/offset/age, `tail` (`attached|retrying|ended|killed|refused`), the
fleet's own node verdict (`sparkrun cluster status --json` — the `ClusterStatus.errors` map, never a
tailer's ssh failure), container and serve-child state, the probe timestamp (`probe_t`), the
launcher rc and the rotation count; `state`/`tail` describe this log channel, never the boot's
liveness, and a terminal frame carries `state`/`reason`. Reconnects resume with `tail -q -c +<off+1> -F`, rotation renames
to `run.log.1`, and a live claim refuses a second tailer. The bash path's equivalent is
`tools/run-log-tail.py`, the verdict reader is `tools/run-log-state.py`, and the terminal viewer (the
sparkrun monitor has no arbitrary-file option) is `tools/run-log-view.py` — a receipt's `run.log`, or
any `omp` JSONL transcript with `--log`, rendered with each event's kind and filterable with
`--kind`/`--no-thinking`/`--results`.

## System Topology

```mermaid
graph LR
  subgraph Op [Operator Surface - Full Parity]
    WEB[Web UI: Work DAG + Enqueue + Discovery Log + Lane + Fleet + Gates]
    CLI[CLI: autofactory/bin/autofactory]
  end

  subgraph WS [Workstation: slopfarm - autofactoryd]
    API[REST + SSE HTTP Server]
    DB[(SQLite WAL: ~/.local/share/autofactory/factory.db)]
    SCH[Deterministic Scheduler + State Machine]
    OMP[Stage-Scoped omp JSON Workers]
    GIT[Disposable Clone + gh PR Publisher]
    PERF[Python Executor + Watchdog + Benchmarks]
  end

  subgraph Ext [External Services + Cluster]
    MCP[HF + GitHub + Kagi MCP]
    GH[GitHub Origin + gate.yml PRs]
    HEAD[Head .30: sparkrun CLI + stage dir]
    WOPR[WOPR .30-.35 + BeeGFS]
  end

  WEB <-->|HTTP JSON + SSE| API
  CLI <-->|HTTP JSON + SSE| API
  API <--> DB
  SCH <--> DB
  SCH -->|Discovery / Fit / Pre-Prod / Inclusion| OMP
  OMP -->|read-only MCP| MCP
  OMP -->|isolated clone| GIT
  GIT -->|autofactory/item PR| GH
  SCH -->|Asset Acquisition - deterministic| ACQ[Asset pipeline: probe / gate / hf download / container build]
  ACQ -->|SSH/head or build lease| HEAD
  SCH -->|Performance Assessment - zero LLM| PERF
  PERF -->|SSH stage bundle + sparkrun + harvest| HEAD
  HEAD -->|200GbE CX7 RoCE| WOPR
```

## Two-Track State Machine and Approval Gates

Every work item moves through deterministic stages managed exclusively by Python transactions in `db.py`
(`FactoryDB.transition_item`). An item has one of two tracks (`models.Track`): `production`, for
runtimes and recipes bound for production, and `support`, for research, development, updates, and
troubleshooting. The five-stage pipeline applies only to production-bound work; support work has its own
queue and states. Both tracks share the terminal `done` and `retired` states.

Production stages:

```mermaid
stateDiagram-v2
  [*] --> discovery
  discovery --> fit_assessment : operator or intake policy promote
  discovery --> retired
  fit_assessment --> pre_production : post_fit (+ license_unlock) approved
  fit_assessment --> retired
  pre_production --> performance_assessment : asset_acquisition approved & validate pass
  pre_production --> retired
  performance_assessment --> inclusion_assessment : field-verified measured receipt
  performance_assessment --> pre_production : failure_triage re-author
  performance_assessment --> retired
  inclusion_assessment --> done : ship_or_retire approved (PR merged/shipped)
  inclusion_assessment --> retired : ship_or_retire approved (attic PR)
  inclusion_assessment --> performance_assessment : retest
  done --> performance_assessment : operator retest

  state "asset acquisition (asset card)" as asset_acquisition
  asset_acquisition --> done : probe ok or acquisition verified
  asset_acquisition --> retired : owner rejected acquisition
```

Missing checkpoints and container images are separate deterministic production cards
(`kind=asset`, stage `asset_acquisition`): consumers call `ensure_asset_for_consumer`, which
creates or reuses the card keyed by `download:<repo>@<revision>` or the consumer-independent
content key `build:<sha256(BuildSpec + Dockerfile content)>` (matching legacy consumer-prefixed keys
by requirement digest), and adds the dependency `asset -> consumer`. Build admission validates the
fit requirement's `recipe_path` existence (or explicit `new_recipe`) and checkpoint/vector/runtime
consistency with the consumer. Consumer stages (preprod/perf preflight, support authoring requires
and support verifying pre-lease probe) requeue `queued` at their current stage; the scheduler skips
them `blocked_by:<asset>` until the card reaches `done` or `retired`. The asset stage runs
deterministically: probe the head snapshot, open the owner `asset_acquisition` gate on the asset
card (autonomy may approve at creation), acquire (head `hf download` after storage admission, or
`ContainerImageBuilder` on the consumer checkout/workspace), verify the post-probe or builder
digest, then `done`. Transient failures retry with backoff to `max_retries`; exhaustion opens a
technical `failure_triage` gate on the card; auth failures open `license_unlock`. Owner rejection
retires the card and the next consumer hook opens one deduped pending owner `failure_triage` gate
per live consumer with the root-cause message, never recreating the card. Done asset cards appear
on Shipped and the daily report (`no_pr_reason` records the empty PR contract). Asset cards run
in the scheduler's mechanical prefix and are exempt from the spend hard stop and production
track/stage caps, bounded by `max_parallel_runs` only.

Support stages:

```mermaid
stateDiagram-v2
  [*] --> backlog
  backlog --> researching
  researching --> authoring
  researching --> backlog
  authoring --> verifying
  authoring --> researching
  authoring --> backlog
  verifying --> done
  verifying --> authoring
  verifying --> researching
  done --> verifying : operator reopen
  backlog --> retired
  researching --> retired
  authoring --> retired
  verifying --> retired
```

A discovery sweep lands each novel candidate at `Stage.DISCOVERY` / `queued` on the production track as
a holding stage. The scheduler never dispatches `discovery` (`scheduler.rank_queued_items` excludes it),
and discovery candidates are never approval gates, so they do not appear in the Approval Inbox. The
Discovery page lists them with an accept action (`POST /api/items/{id}/promote`, which transitions the
candidate to `fit_assessment` / `queued`) and a reject action (`POST /api/items/{id}/cancel`, which
retires it); the Work DAG shows them as cards under the Discovery source node. Discovery progress is written to the
`events` table and streamed live over SSE, so the Web UI and `autofactory discover` follow a sweep as it
runs. A targeted run carries the operator's prompt/URLs as the whole scope and skips the sources
file. The stage input carries `census`: the checked-in `tools/recipe-census.json` snapshot (recipes,
attic, one row per family), the live queued Discovery cards and the authored-but-unlanded arms. The
census is bounded at 120,000 characters (the prompt goes on stdin, so the model context is the
limit): over budget it keeps the newest 40 rows per list, keeps per-family/quant counts for the
dropped rows, and names the omitted count in `census.summarised.marker`; a prompt still over the
150,000-character stage budget is refused as `prompt_over_budget` rather than sent. Each
candidate gets a deterministic `discovery_quality.score_candidate` score stored as
`spec.quality`; >= 50 is refused `low_confidence`, a same-family shipped match carrying an
evidence/math/availability signal is refused `existing_better`, and a candidate whose trailing
4-digit checkpoint token is newer than that arm's is refused `supersede_required`. Exact
`(family, size, quant, runtime)` equality is `duplicate_variant` and cannot be overridden.

A candidate may supersede the live recipe it replaces (`spec.supersedes` = `recipe_path`,
`served_model_name`, `why`). `discovery_screen.validate_supersede` checks the link when the card is
created, first match wins over `malformed`, `missing_reason`, `wrong_card_kind`, `same_path`,
`missing_recipe`, `retired_only`, `no_served_id`, `served_mismatch` and `claimed_elsewhere`; a refused
link is kept as `spec.supersede_refused` and the card lands unlinked, and a validated link is the one
thing that overrides an `already_published` or `supersede_required` screen rejection. Pre-Production
re-asserts the authored recipe's served id against the link before a boot is spent (dropping the link
as `served_mismatch` otherwise) and refuses a re-pin or maintenance card naming another arm's file.
On ship, `pipeline/inclusion.apply_inclusion_decision` validates the whole swap before touching a
file and lands it in one commit: the new recipe, the old file in `attic/<lane>/` with an
`ARMS-MANIFEST.md` entry, the removed root README row and lane footnote, and only the old arm's
mods/Dockerfiles that no surviving tracked file references (kept ones are listed in the manifest).
The `supersede` decision class (default off) is what lets an approved ship do this unattended.

Discovery is a three-stage track (`Track.DISCOVERY`). `scout` is run-only: the `discovery`
scheduled task drives the sweep and no item ever holds the stage. The sweep lands candidates at
the holding stage its kind selects — `intake_new` for `model`/`runtime`/`combo`, `intake_repin`
for `repin` — and the scheduler never dispatches either. The only exit is the declared
cross-track edge to production `fit_assessment` (`CROSS_TRACK_TRANSITIONS`), taken by an
operator's accept on the Discovery page or by the stage's intake policy on the tick. A
promotion is a normal transition to `queued` — the same tick can dispatch it — and the decision
lands on the item under `spec.intake` with its reason and actor (once per changed reason, so a
stable wait costs no writes). Nothing is promoted whose merge lane owns it, whose subject
another live card already owns, whose recipe file is gone, whose node shape the fleet cannot
hold, whose support deploy has not landed, whose gates are unresolved, or while the spend
budget is stopped.

The two intake policies are live operator data, not config: `stagepolicy.StagePolicyStore` keeps
`<state_dir>/stage-policies.json` (mtime/size guard, atomic write, a malformed file keeps the
last good document and refuses writes; `stage_policies.updated` audit), and the scheduler reads
it once per tick. `intake_new` runs at most once per `min_interval_s` (300 s shipped), promotes
1 per pass / 8 per UTC day / 8 in flight, only cards at least an hour old, and only kinds
model/runtime/combo; it ships disabled. Before admitting a card it scans the arms once and
screens it (`discovery_screen.screen_candidate`, an accepted `supersedes` link re-validated);
a refusal is terminal — logged in `discovery_refusals` under the sweep's subject key, audited
`discovery.screened_out`, then deleted, and the sweep/census known set returns the key as
`previously_refused` so the identical card is never offered again. Two cards are not refusals:
a non-discovery-source card (`source_not_selected`) moves to the support backlog as kept work
(`spec.intake` decision `routed`, event `item.intake_routed`), and a discovery card of a kind
no holding lane consumes (`kind_not_supported`) is retired (`spec.intake` decision `retired`,
event `item.intake_retired`); neither is refused forever. `intake_repin` ships enabled,
runs every tick, and carries the re-pin ceilings (`0` = unbounded). The autonomy class seeds
`intake_repin.enabled` once, when the store is first created, and is audit-only afterwards.
`GET /api/discovery/track` returns the three stages (scout from its scheduled row; intake from
the store plus `stage_state`) with queue depth and the refusal log; `PUT` takes `{stage, policy}`
and refuses `scout`, which is edited as the `discovery` scheduled row. The web panel, the TUI's
`d` screen and `autofactory track show|set` all use that one API. The legacy
`[scheduler.intake]` table is split by kind into the store at startup, audited
`stage_policies.migrated`, removed from `config.toml` (backup, atomic line surgery) and guarded
by `<state_dir>/stage-policies.migrated.json`; the live scheduler never reads it.

Every sweep also mines the operator's lead list at `<state_dir>/discovery-sources.json` (up to 50 URLs
and search terms, `GET/POST/DELETE /api/discovery/sources`, panel on the Discovery page): the sweep
reads each URL and runs each search term within its 12-call budget before looking elsewhere, a
malformed file fails the sweep before any `omp` turn and is never overwritten, and an empty list
leaves the stage input unchanged.

A queued card can also ask for one bounded agent review (`POST /api/items/<id>/review`,
`autofactory review <item-id>`, or the button on the card). The request claims the card under CAS
with a TTL of the stage's time cap plus five minutes, so a second click is refused while the first
turn is live and a dead daemon cannot wedge the card; the `discovery_review` turn ($0.50 / 600 s,
`@task`) runs read-only (`read`/`grep`/`find`/`web_search`) over the card and the operator's context,
and its verdict either retires the card in the same step with a cited reason or rewrites only
`rationale`, `existing_recipe` and `why_not_duplicate` through guards in one CAS write that audits
before and after on the item's event stream. A failed turn or a refused guard leaves the card
untouched and counts, at three it says decide manually, and the orphan sweep skips Discovery runs
because the card stays queued while its review runs. Reviews are manual only: nothing schedules one
and an edit never re-runs it.

The scheduler dispatches production-track items and support-track items at `backlog`,
`researching`, `authoring`, or `verifying`; with `[scheduler] support_dispatch` false the support
track is still ranked but only merge jobs stay eligible, so a dormant switch can never disable the
Merge button. At dispatch, the operator's `largest_fit_first` rule orders eligible candidates by
`node_cost` descending among those that fit the current free unfenced/unleased nodes before the
tier/weight/queue-age rank, so a multi-node reservation is placed while its nodes are together. A
deliberate dispatch window on a resumed backlog takes a reservation with an expiry, not a pause or
a fence, because the scheduler already honours leases and an expiry cannot be forgotten. A
candidate that does not fit is skipped, never partially placed, and smaller work proceeds. A
dispatch whose handler defers for the same reason and blocker set is deduped, not re-attempted
every tick: the repeat bumps `item_deferrals.count`/`last_seen_at` and holds the item for
`scheduler.deferral_cooldown_s` (default 60 s), so the wait costs one deferral row instead of a
queued→running→queued version pair; a changed reason or blocker set starts a new row and writes
the transition, and `GET /api/items` carries the row as `deferral`. The
tier/weight/queue-age order breaks ties, production precedes support on a tie, and an item queued
past `queue_starve_s` (default 900 s) is boosted above larger non-starved work. Merge jobs and
repair cards reserve no nodes and keep their prefix. Support runs under the single track cap, and
no support stage leases a node unless a `verifying` item carries an explicit
`spec.support.verification_boot`. The merge queue is the first exception to the
support caps; asset cards (`kind=asset`, stage `asset_acquisition`) also run in the mechanical
prefix, exempt from the spend hard stop and production track/stage caps but bounded by the global
cap: a `merge_pr` job (the board's Merge button, `POST /api/prs/{n}/merge`) runs in a lane
of its own — its cap is the optional `merge_lane_cap` (`scheduler` config or
`scheduler-limits.json`; absent or null = unlimited, the shipped default; a positive integer caps
with skip reason `at_merge_lane_limit`; 0 is refused) — and it never consumes the support track or a
support stage cap, it ranks
ahead of agent work, and it is exempt from `max_parallel_runs` because it runs no `omp` turn. The
second exception is its repair cards: a maintenance item on the support track whose spec carries the
merge code's `merge_fix` block is a merge repair, runs under the optional top-level `merge_repair`
lever (`scheduler-limits.json`; absent or null = unlimited, the shipped default; a positive integer
caps with skip reason `at_repair_limit`; 0 stops starts), consumes no support track or
nonzero/null stage cap (an explicit zero stage cap on the repair's own stage is absolute and
refuses the start with `at_stage_limit:<stage>`), stays bounded by `max_parallel_runs`, and ranks
after merges and before production; `support_dispatch=false` still stops its agent work. The same
absolute zero stage cap blocks ordinary dispatch and `queued_no_run` forced turns; values above
zero and absent/null caps keep their existing forced-turn and repair-exemption behavior.
Beside that lane, one reconcile pass observes GitHub's merge queue instead of landing one PR per
lane slot. With `[scheduler.merge_batch] enabled = true` (the default) the fill stops direct
enqueue and queues per-PR merge jobs instead; `enabled = false` restores the legacy fill that
enqueues every green, mergeable (`MERGEABLE`, `CLEAN` or `BEHIND`), non-draft, owner-done factory
PR with `gh pr merge --merge --auto` (`scheduler.merge_queue_fill`, default on). Both read
membership and `queue_entries`/`queue_config` over GraphQL (`gh pr view --json` has no queue
field), cap at `scheduler.merge_queue_depth` (default 20) minus visible entries and pending arms,
and skip observers for PRs with a live merge job, which own their own queue events. Fail-closed:
an unreadable rules probe, a base without a required `gate` check, or an unreadable queue means
nothing is enqueued and the error is reported. GitHub still builds and merges one merge group at a
time, so depth buys a continuously fed queue, not parallel merges. Per-PR state lives in
`pr.merge_queue_enqueued|entered|ejected|rearmed` events; a queue arm uses `--auto` in the merge
job too and polls the GraphQL queue probe (a probe failure defers, never infers ejection).
Queue waits use an adaptive budget from depth × measured completed merge-group duration
(`depth*group*1.5 + group`), rebased when duration or depth drifts past `drain_drift_ratio`;
an ejection is classified as conflict/red/flake/unknown/lost and recovered under
`queue_retries`: conflict re-prepares and re-arms, red blocks with a repair card, flake retries
re-arm the same gated head without regating, and exhaustion opens a `merge_queue_ejection`
resolver case and blocks the job while the PR stays open. `health.resolver_candidates` keeps
that case an active anomaly while the merge job owns it; retiring, dismissing or clearing the
case clears `queue_resolver_case` and re-queues a blocked job for fresh evaluation/repair, and
stale or `unavailable` markers no longer make reconcile or the wait sweep skip forever. A
blocked job does not hide a healthy PR: the old worker arm-timeout block still classifies
`stale_merge_block`, while live resolver-owned exhausted blocks wait. `GET /api/prs/reconcile` reports `queued_before`, `armed_pending`,
`free_slots`, `enqueued`, `queue_entries`, `queue_config`, `merge_group_seconds` and
`drain_minutes`, and the PR board shows each PR's queue state, batch position, retries and
resolver case.
Batching (`pipeline/merge_batch.py`, default on; `batch_size=0` derives the cap from GitHub's
`maximumEntriesToMerge`, capped by free slots) runs inside merge jobs under `merge_lock` for
prepare/enqueue and lock-free for CI: it selects eligible queued merge jobs (operator Merge-button
and owner-eligible auto jobs, same origin only, forks refused), sequentially rebases each onto the
predicted predecessor tip in one throwaway clone, gates the combined tree (bisecting red prefixes
up to `max_gate_runs`, blocking a single culprit with a repair card or opening a resolver case for
an interaction), retains every original head under `refs/autofactory/merge-batch/`, pushes the chain
with `--force-with-lease`, waits for combined checks, enqueues members in order with
`--match-head-commit`, and persists batch membership in each member's merge spec with append-only
`merge_batch.*` events. Aborting after push, ejection of one member (including the ejected PR), a
mid-enqueue refusal or an expired lease restores affected non-merged branches to their original
heads with `--force-with-lease` and drops the retained refs, so stacked peer commits cannot leak
into a later single-PR merge; ejection also cancels and dequeues later suffix members so they
re-plan. When every member merges — by the batch worker or by PR reconciliation — the batch
records `completed`. A small ready batch enqueues immediately rather than waiting for
`minimumEntriesToMerge`. Reconcile routes any owner-ready PR (factory or non-factory branch)
through the same merge-job/batch path, and operator Merge-button jobs stay eligible without
the policy owner gate while drafts, closed PRs, unknown owners and forks remain fail-closed.
The job holds the DB-backed `merge_lock` row in two separate scopes
(`FactoryDB.acquire_merge_lock`): PREPARE (resolve, fast path, clone, rebase, gate, push) and ADMIT
(re-view the PR, prove the base, `gh pr merge --match-head-commit`). The CI wait runs between them
with no lock held, and merge dispatch is single-flight (other queued merge jobs wait with
`merge_in_flight`), so no competing job overlaps a prepare or batch wait while one prepare and one
merge call stay in flight at a time. A merge that finds the lock held at prepare
defers with a 10 s backoff (`MERGE_LOCK_RETRY_S`); admission polls the lock for up to
`MERGE_ADMIT_LOCK_WAIT_S` (120 s) and then defers, because the competing scope is bounded by the
gate timeout or the merge call's 300 s. The row records the holder process
(`pid:boot_id:starttime`): a live recorded process is never displaced even past its expiry, a
dead one (or an empty legacy row past its TTL) is taken over with a `merge.lock_taken_over`
event, acquisition and the liveness read share one transaction so racers serialize, startup
clears a dead or empty row, and a heartbeat thread renews each locked scope once a minute (a failed
start aborts that scope). The TTL is ten minutes, so it only bounds a row nobody
renews; where no process signature can be read the fallback lease stays above the gate and CI
timeouts. A merge also defers (five-minute backoff, nothing
cloned or rebased) while a `merge_fix` repair card for the same PR is still active — queued or
running anywhere, or parked in backlog/researching/authoring/verifying — so a repair and a rebase
cannot push to one branch at the same time. After its own force-push the job polls the PR's reported
head (five-second interval, `HEAD_CONVERGE_S` two-minute bound) until GitHub confirms the pushed
sha, and only then trusts the check rollup; a record that never catches up blocks as a tooling
verdict naming both shas and spawns no repair card. A PR GitHub already reports mergeable with
green checks whose changed files are disjoint from what moved on the base since the merge base
takes the no-rebase fast path instead: neither side may touch a coupled path (`mods/`, `tools/`,
`tests/`, `autofactory/`, `.github/`, root files), the local gate runs on the tree that will
actually land (a local no-ff merge of the head with the current base), the PR is re-read
immediately before the merge, `origin/<base>` is re-read and must still equal the base the gate ran
on (a move falls back to the rebase path, which re-gates against the new tip), and the merge pins
the gated head with `--match-head-commit`; any
guard failure falls back to the rebase path. The rebase path itself lands only on the base it
tested: `spec.merge.gated_base` records the base commit the gated tree was rebased onto, a base
that moves after the gate re-prepares in the same round (two attempts per round), a base that moves
before admission starts the next round, and after three rounds the job defers for 60 s with a
`prepare`/`admit` step event. Admission re-reads the PR and refuses a moved head, then refuses a
base that no longer equals `gated_base`; GitHub's checks run per head push, not against a base, so
this equality is what makes the CI verdict cover the combination that actually lands. When the
base branch's rules make GitHub
authoritative the check wait is handed over instead: both queue and `gate`-check modes arm with
`gh pr merge --merge --auto --match-head-commit <sha>`, `spec.merge.state` becomes `armed` (mode,
owner `github`, armed head and time) and the job requeues for a one-minute poll without holding
`merge_lock` for the wait; the poll finishes on merged, blocks on closed, and for auto mode stops
the arm (`--disable-auto`) and falls back when the head moved, the auto-merge request vanished,
the PR is dirty/draft/behind, or thirty minutes pass without a merge (tooling block, no card).
Queue mode trusts GitHub's queue probe: it records entry/ejection transitions, rebases the
adaptive deadline, and recovers by ejection class as described above; a queue arming also
dequeues when retired. No required check, a
probe error, a refused arm or a second auto-mode arm keeps the synchronous path, a PR armed
elsewhere blocks and is never adopted, and retiring an armed job stops its arm; `gate.yml` carries
`merge_group:` so queue branches run the same gate. A second request for a blocked job (`POST
/api/prs/{n}/merge` again, the board's Retry merge button) re-queues that same job — never a new one.
A local-gate pass is cached in `gate_pass_cache`, keyed by the exact tree (`git rev-parse
HEAD^{tree}` in the merge clone, after any rebase), the base commit
(`refs/remotes/<remote>/<base>`), and a gate version (a hand-bumped epoch plus a digest of the gate
command list). Only passes are stored: a red gate always re-runs, any change to the tree, the base
or the commands misses, a retried job whose inputs match records a cached-pass step and skips the
run, and the table is pruned to 200 rows on write (introduced at schema version 11). The cache assumes the gate
depends only on the checked-out tree, the commands and the toolchain; a future gate step that reads
git history, remotes or other ambient state must bump the epoch constant.
Task support work still accepts operator `advance`,
`reassess`, retry, park, and cancel requests. Production item statuses are `queued`, `running`,
`troubleshooting` (daemon-owned), `awaiting_approval`, `blocked`, `parked`, `done`, and `retired`.
`awaiting_approval` is the owner's queue: on the support track the transition requires a pending
owner gate, and a deferred or technical-only card leaves the item `blocked` with the reason recorded;
`health.awaiting_without_owner_gate` reports any leftover as a support violation. Production work is
never blocked by this rule: a deferred owner gate carried by a support item returns the item to
`queued` at its stage with a reason naming that item, and `health.production_waiting_on_delegation`
reports it as “waiting on delegated support item X” without flagging it.
Reassessment (`POST /api/items/{id}/reassess`) is an
administrative reclassification: it validates the new track/stage/status pair, bypasses gate blocking,
and records an `item.reassessed` event. It is the audited path for moving a misclassified card between
tracks or states. Operators may not set `troubleshooting` through creation or reassessment; the
`stop-troubleshooting` action ends an automatic episode and escalates it.

### Item Sources

Every item records an immutable-at-creation source: `discovery` (landed by the discovery sweep),
`operator` (a manual request via UI/API/CLI), or `maintenance` (pin moves, refreshes, updates).
`POST /api/items` accepts `source`; the discovery sweep stamps `discovery`, the legacy importer maps
`repin`/`pin-` rows to `maintenance` and everything else to `operator`. Reassessment
(`POST /api/items/{id}/reassess`) may correct the source; it is the only path that changes it after
creation. The Work DAG roots each card under its source node.

### Gates: four decisions, one interrupt, one exhaustion

| Gate Type | Trigger Condition | Resolution Effect |
|---|---|---|
| `post_fit` | Fit Assessment completes with viable GB10 fit | Operator approves progression to `pre_production`, defers, or rejects/retires |
| `license_unlock` | Candidate carries a gated HF repo, non-commercial license, or restricted/unknown license | Operator accepts terms or records policy ruling before weight download or shipping |
| `asset_acquisition` | An asset card needs a BeeGFS HF checkpoint download or an arm64 GHCR container build | Lives on the asset card, not the consumer; owner approves the plan, autonomy approves it when every requirement is a download or build the factory can execute, while access/credentials/licenses stay owner-held |
| `ship_or_retire` | Inclusion Assessment produces side-by-side lane metrics and draft promotion/retirement diffs | Operator approves root/lane `README.md` promotion PR, `attic/<lane>/` archival PR, or retest |
| `unknown_exception` | Unhandled internal, tool, or SSH exception, or a daemon restart leaves an item `running`/`troubleshooting` | Releases held fleet lease after verified teardown, waits the item in `blocked` (technical card, never the owner's `awaiting_approval` queue), surfaces traceback |
| `failure_triage` | Bounded troubleshooting chooses escalation, exhausts 3 attempts / 2 reassessments / 2 h, or its triage turn fails; a support item also uses it for a strategy/spend/external-access decision (`decision_kind`) and for the 6-run/$10 support episode bound (`decision_kind: loop`) | Operator inspects the attempt log and evidence manifest and chooses retry, repair, park, or retire. An approved decision returns the support item to its stage; a rejected one retires it |

Every gate's `details` carries the item's model identity (`model_title`, `model_repo`,
`model_revision`, `license_status`, public `source_urls`, `model_card_url`). The Approval Inbox
renders that model line, a Hugging Face model-card link, and — for a pre-production asset download
that failed with a license/authorization signature — the `signature` and redacted `signature_detail`.
A classified download authorization failure (`GatedRepoError`, gated/restricted text,
authentication/agreement text, `PermissionDenied`, or 401/403 with HF download context) opens
`license_unlock` instead of `failure_triage`; lock contention, 5xx, timeouts, connection, disk,
checksum, and plain 404 failures remain non-license.

#### Owner-gate autonomy (`autonomy.py`)

Routine owner gates resolve without the operator unless a per-type switch says otherwise. The
policy is one boolean per owner-capable gate type (`post_fit`, `license_unlock`,
`asset_acquisition`, `ship_or_retire`, `failure_triage`) seeded from `[gates.auto_approve]` in
`config.toml` (missing key = `true`) and overlaid live by `<state_dir>/gate-autonomy.json`
(`{"auto_approve": {"<type>": bool}}`, mtime/size re-read, atomic write; a malformed file keeps the
last good policy and is reported in `GET /api/gates/autonomy` and its `file_error`). A resolver runs
at startup recovery and before every scheduler tick; it uses `FactoryDB.resolve_gate` with
`gates.default_transition` exactly as the manual approve route does, so item transitions,
`awaiting_approval` repairs and CAS/race behavior are identical. Audit: `gate.resolved` with actor
`policy` plus `gate.auto_resolved` (gate id/type/decision/policy). Decisions are fail-closed:
`post_fit`, `license_unlock`, owner-stamped `asset_acquisition` whose requirements the factory can
execute (download, container build), and an owner-boundary `failure_triage` with an explicit
`details.on_approval` action approve; an `asset_acquisition` gate carrying external access,
credentials or a license stays pending (only the owner may grant those), and so does any gate whose
`boundary` is `access`/`credential`/`licence`; `ship_or_retire` approves only when its own
`details.recommendation` is `ship` or `retire` (passing that recommendation into
the gate details, which the inclusion handler then publishes); everything else stays pending with a
deduplicated `gate.auto_resolve_skipped` warning event. Technical/delegated gates, `unknown_exception`,
deferred owner gates and discovery candidates are never touched, and discovery accept/reject stays
the operator's routine decision. `POST /api/gates/autonomy`
`{"gate_type", "auto_approve", "actor"}` flips one switch and records `gate.autonomy_updated`;
a switched-off type leaves its gates pending, and switching it on resolves them at the next pass.

**One view model (`autonomy.overview`).** The web panel, the TUI Autonomy screen and the CLI render
the same rows from `autonomy.overview(store, db, budget=...)`: the gate-type masters, the extra
switches (`pr_merge`) and the decision classes, each carrying its composite `key`
(`gate_type:<name>`, `switch:<name>`, `class:<name>`), label, effective on/off value, executable
flag, enablement text and live holdings (count, up to three titles, remainder). The effective values
come from `AutonomyStore.report()` — the same `gate-autonomy.json` the setters write — and the
holdings from the same `decision_class` classifier the resolver uses. The web page groups the class
rows by risk and posts the existing forms; the TUI table shows every row with a holdings column and
refuses a non-executable class; `GET /api/gates/autonomy` carries the rows as `overview` and
`autofactory autonomy [show] [--json]` prints them, while `autofactory autonomy set <key> on|off`
posts through the same API and setter as the web switch (`autonomy set class:ambiguity on` is
refused because the class is not executable).

**Decision classes and the re-pin gate (`autonomy.decision_class`, `repin.py`).** A second map in
the same file, `decision_classes`, carries one stable switch per derived class (`post_fit`,
`model_download`, `spend`, `container_build`, `failure_triage`, `repin`, `ship_or_retire`,
`structural_change`, `external_access`, `credentials`, `licence`, `ambiguity`); a key this build does
not know is kept in the file, ignored, warned once and surfaced as `report()["ignored_keys"]` (the
Inbox panel and `autofactory autonomy` name it), so an older daemon never silently drops a newer
build's switch, while a known key with a non-boolean value still rejects the document. A gate resolves only
when its class and its gate type are both on. A re-pin item's `ship_or_retire` card with
`recommendation=ship` is the `repin` class, on by default. A re-pin needs `spec.repin.trigger`
(`security`, `improvement` above +5 % at the paired cell, `repair`, or `operator`); drift with no
trigger retires from Discovery with `no_trigger`, and a verified CVSS>7 security pin waits on the
operator's `security` authorization before any boot. `repin_ingest.reconcile_untriaged` applies
this rule to every queued/awaiting card (dry-run by default; `autofactory repin reconcile --apply`). The producer is
`FactoryDB.open_gate`: for that card it records `details.repin` from what is already on record —
the item spec's resolved pin diff (`spec.updates.deterministic.proposed_change`), the newest boot
receipt, a quality axis carrying a `band` (or `quality.not_applicable` with `recorded_by`), and the
candidate receipt's own `throughput.paired_baseline` (`receipt_id`, `design` = `abba`/`interleaved`,
`cell`, `tolerance_pct`). `resolve_owner_gates` hands that card to `repin.decide`, which approves
only a healthy boot receipt whose resolved image/model line carries the new pin, a quality score
inside its band, and a decode cell above its paired baseline by the trigger's threshold (or, for a
security/repair trigger, inside its widened or parity band); otherwise the evaluator records exactly
one code — `no_trigger`, `no_measurable_improvement`, `no_measurable_quality_improvement`,
`unverified_security_trigger`, `security_authorization_required`, or one of the evidence codes —
which the inbox card shows as the reason it is still pending. A
cross-window comparison is never accepted as a baseline.

All four pieces are produced unattended. The census writes the resolved diff onto the card at
creation (`pipeline/updates.py`); a finding with no resolved old → new value lands retired at
ingest (`needs_agent`) instead of queued, so no card waits for a turn that does not exist. Before promoting, the ingest pass runs
`workspace.run_recipe_validate` — `sparkrun recipe validate --json` plus the tracked-text guards —
and refuses a card whose tracked recipe already fails it (`spec.repin.refusal = validation_failed`
with the error code, path and line), so the cap is spent on cards that can ship. The scheduler's
ingest pass (`repin_ingest.py`) promotes
executable re-pin cards out of Discovery itself while the class is on — no agent claim, no owner
click — one per tick, four per day, at most two in flight, stalest pin first (severity, then the
oldest census observation, then card age), to `fit_assessment`; it refuses and records on the card
`needs_agent`, `duplicate_pin`, `recipe_missing`, `budget_exceeded`, `nodes_unavailable`,
`cap_in_flight` and `retest_budget_spent` (the card's own boot allowance,
`levels.retest.per_item`). No card inherits another card's boot: cards resolving to the identical
pin move promote separately and each runs its own measurement; a card left at
`inclusion_assessment` by the retired link mechanism is requeued to `fit_assessment` once by
`repin_ingest.requeue_unmeasured`. Pre-Production stages the card's pin as a workspace-only
`zz-<stem>-retest.yaml` probe beside the shipped recipe (`repin.retest_probe`, recorded as
`spec.retest`) and hands the probe to the authoring turn; a pin line it cannot place fails the
stage (`repin-pin-not-applied`). Performance Assessment records the pin the booted recipe names
(`repin.resolved_pin` → the receipt's `image_digest`/`model_revision`) under the shipped path
(`spec.retest.original`), and for a re-pin arm measured
by a ladder it
boots an ABBA pair on the same lease and host — candidate, baseline, baseline, candidate — where the
baseline leg is the same recipe reverted to the card's `from` pin (`perf._write_baseline_recipe`).
A media-lane arm on a runtime with no media task runner (llama.cpp) is measured by the text
ladder (`perf.measured_lane_kind`) and a decision arm by its `/v1/systemone` req/s ladder
(`benchmarks/decision.py`), so both can be paired in one window; the gate compares the cell in
the lane's own unit (decode tok/s, or req/s for decision). The pair's two legs are averaged per
rung (`repin.aggregate_cells`) and the candidate receipt
carries `throughput.paired_baseline` with `design=abba`; each quality band is the baseline's own
cell score minus the stated tolerance (`repin.banded_quality`, `TOLERANCE_PCT`, overridable by
`spec.repin.tolerance_pct`). A pair that cannot be built or does not complete is an unmeasured run
that retries the measurement, never a card parked at the gate.

**Two-pass working-condition contract (`benchmarks/working_conditions.py`, `pipeline/perf.py`).**
Every recipe benchmark runs the same ladder twice on one boot: a cold/first pass immediately
after readiness, a fixed explicit preheat, then a warm/steady-state pass. `throughput` mirrors
the warm pass at its top level (primary practical working-condition evidence) and carries
`working_conditions` with `order: ["cold", "preheat", "warm"]`, separate `cold` and `warm`
payloads, the recorded preheat spec/result, and cache/row-cache/telemetry context so a
warmup-order delta cannot be mistaken for a recipe configuration or cache-size effect.
`benchmarks/receipts.py` refuses cold-only, missing-warm or order-conflated receipts; legacy
stored receipts keep their recorded verdict and are not re-evaluated. `repin.aggregate_cells`
means both passes across pair legs and preserves the combined `working_conditions` record.

**Item budget (`estimates.item_budget`, carried in `spec.budget`).** Every card carries its own
allowance, written at creation (`FactoryDB.create_item`): an explicit `spec.budget.allowed_h` /
`allowed_usd` wins, else the live `spend-budget.json` `item_default_budget`, else the
`[budget] item_allowed_h` / `item_allowed_usd` config fallback (12 h / $3). An explicit pair IS the
ceiling — even when it is below the derived track base ($5.25 production, $3.75 support); the
derived base (the track's `omp.stages.*` budgets summed) is the fallback only for a card with no
explicit pair. `FactoryDB.set_item_budget` validates the pair (> 0 h, >= $0, finite) and writes it
with `item.budget_set` (before/after, actor, note); `POST /api/items/{id}/budget
{allowed_h, allowed_usd, actor, note}` is its route. `autofactory budget backfill [--apply]` is the
idempotent one-off that writes the default on pre-existing cards, recording the prior pair and the
extensions it replaced in `spec.budget.history`.

**Item-budget overage (`estimates.budget_overage`, settled from `runtime._settle`).** A stage
transition is the only trigger — nothing polls. When measured money (every recorded
`stage_runs.cost_usd`) or real elapsed time (`estimates.run_seconds`; interrupted runs excluded,
never capped per stage) exceeds the card's allowance plus granted extensions, the runtime calls
`gates.settle_budget_overage` — never an owner gate. `estimates.item_ceiling` bounds it: the card's
allowance plus one pass of its track's declared step rows (the levels document). Inside the ceiling
the allowance is extended by measured + the waiting step − allowed (`db.extend_item_budget`,
`item.budget_extended` with `automatic: true` and a `spec.budget.history` entry); past the ceiling
the card retires with a recorded verdict (`item.budget_exhausted`, shown in the daily report's
System notices). Only a queued item is checked; the scheduler's spend fence bounds actual spend,
so the path stops asking rather than spending past the operator's budget. `autofactory gates
reconcile [--apply]` settles any legacy `origin=item_budget` card to its verdict and voids the
card, re-homes technical escalations to the failure pipeline, and returns gate-less
`awaiting_approval` rows to their queues.

The same file carries a top-level `pr_merge` boolean (default `true`): the scheduler pass beside
the gate resolver reconciles every open factory PR through `FactoryDB.request_pr_merge`, the board
Merge button's own path. It links a PR to its item by recorded URL,
`spec.support.artifacts.pr_url`, branch, or the body's support-work marker, and fails closed on an
unknown or ambiguous owner. Eligibility is content state: the owning item is `done`, retired by the
inclusion stage's own retirement PR (`spec.pr_title` starts with `Retire `), or its live head
equals the commit it authored and validated while no support turn is actively authoring and no
newer non-terminal attempt of the same work exists. A done merge-fix card's branch stands in when
no owning item is recorded. Clean PRs take the lane's free slots before dirty ones; a dirty PR is
queued for the merge worker's own rebase, and a dirty blocked job gets its rebase repair card even
before GitHub reports it mergeable. Unknown ownership or unreadable PR state skips with one
deduplicated `pr.auto_merge_skipped` event; each queue records `pr.auto_merge_queued`. The same
pass reconciles jobs and repair cards whose PR left the open list (merged → job done, closed →
retired, `pr.merge_job_reconciled`; queued repair cards are retired with `item.repair_superseded`
and the dispatcher refuses a card whose PR is proved closed/merged). An open PR is closed only on
evidence — its head merged by another PR or contained in the base (`pr.superseded_closed`) — and
never while a merge job or an active owner holds it. A blocked merge job is re-armed through the
board's own Retry path (`request_pr_merge`) only when the owning item is still eligible, the
job's repair card reached a terminal state after the job blocked, the live PR is open and
GitHub-mergeable, the head moved past the repair card's record with every check green, and at most
two auto-retries were spent (`pr.auto_merge_retried` with the repair and both timestamps). Every
other case skips with a deduplicated reason. A blocked job whose conflict keeps coming back stops
looping: `_pr_repair_exhausted` proves one of four conditions — C1 the same conflicted-path
signature returned after a repair ran since the first block, C2 two failed runs on the repair card
(`validation_failed`/`hygiene_error`), C3 the retry bound is spent with the live head still the
card's recorded head, C4 the card is terminal and the live head still the job's — and
`_escalate_exhausted_pr` opens one owner `failure_triage` gate (`boundary`/`decision_kind`
`structural_change`, `details.conflict` carrying paths, excerpt, both signatures, base/head shas,
retry and repair counts, failed runs and `first_blocked_at`). The job keeps `merge.escalated` so
the retry pass skips `retry_escalated` and classification reports `escalated_to_owner`;
`_apply_pr_escalations` applies exactly one chosen option from the decide route's `option` field
(validated against `details.agent_options`): `approve` re-arms once with the note and one retry
slot, `reject-and-close` closes the PR with the conflict evidence and records
`closed_reason=owner_declined`, `reject-and-leave` leaves it open, records `owner_declined_open`
and stops retrying. Absent an option, APPROVED means `approve` and REJECTED means
`reject-and-close`; a pending escalation is voided when the PR goes terminal, and a gate on a done
card decides the question without moving the card. Every PR also has one `pull_requests` record
(schema 34) written at publish and followed each pass; orphan factory branches are adopted into a
done `item-pr-<N>` card, and the watch's `pr_drain_stalled` finding reports a `factory=1` record
the pass has not observed for `[watch].pr_stale_s` (6 h) without repairing it. `autofactory pr
reconcile` prints the read-only queue/repair/close/wait plan; `--apply` runs it. `GET /api/gates/autonomy` reports `"pr_merge"`
and a POST `{"gate_type": "pr_merge", "auto_approve": bool}` flips it.

#### Deploy-pending fence (`deploy.py`, `scheduled.py`, `deploycheck.py`)

Merged system code reaches the daemon only through `bin/autofactory-deploy`; nothing else links
`main` moving past the deployed checkout to dispatch. Two writers share one marker file: the hourly
`deploy-check` scheduled task raises it, and the deploy command clears it after a proven activation.
`deploy.py` is the single marker contract (`deploy-state.json` with `deployed_head`/`recorded_at`;
`deploy-pending.json` with `deployed_head`/`main_head`/`detected_at`, or an `error` form that fails
closed); `deploycheck.py` is the handler. Each run compares the daemon's pinned `code_identity()`
with `git ls-remote origin refs/heads/main` and checks that the serving worktree is clean. A dirty
worktree or a head that is not the branch tip raises the marker (idempotent: one event on the
transition, the raise time preserved) and finishes `behind`; an unreachable origin or unknown
worktree finishes `unknown` and leaves the fence untouched. When the heads match, the marker is
cleared only on evidence that changed since the raise: a new process signature, or different heads
(`deploy_verified`, `target_withdrawn`). The scheduler reads only the marker each tick, so no daemon
tick shells out to git. A pending marker refuses stage, support and merge dispatch with the stable
reason `deploy_pending` while still running the owner-gate resolver and leaving in-flight runs alone
(narrower than a pause); queued items report `deploy_pending`, never starvation. A malformed or
unreadable marker fails closed: dispatch is refused and the read error is named in health and on the
board. The deploy command is the only writer that clears the marker; no worker may resume or clear
it. The manual `autofactory deploy check` command still runs the recorded-head comparison for an
operator, with exit codes 0 up to date, 1 pending, 2 cannot prove. That comparison is
`deploy.update_pending()` -- the one answer for `deploy check`, `deploy update`, `/api/status`'s
`update_pending`, the health banner, the web badge and the queue viewer. It caches the remote tip in
`deploy-remote-main.json` with the remote tip and the live ahead/behind verdict against the
deployed head (bounded 15 s `git ls-remote` on the CLI/scheduled path); the request path reads the
cache only, so `/api/status` never shells out to git, and status reads the deploy files directly
rather than a cached health snapshot. The marker becomes a secondary hint only when the revision
comparison cannot run; a failed lookup returns `source: "none"` with a reason instead of raising.

#### Per-worker model slots (`roles.py`, `<state_dir>/omp-roles.json`)

Thirteen workers ask `omp` to think for them, and each runs on a named slot (`@task`, `@plan`, …).
`config.toml` stays the hand-edited baseline; the roles page writes choices only, never resolved
values, to the live file `<state_dir>/omp-roles.json` (atomic tmp + `os.replace`, mtime/size
guarded, last-good choices kept and the error surfaced when the file is malformed). Resolution is
re-read per command build, so a change needs no daemon restart, and runs highest layer first:

1. the per-step choice (`stage.<name>`);
2. the work-stream default (`track.production`, `track.support`) for the eight stream-bound
   workers;
3. the screen's global default (`default`);
4. a `config.toml` per-step pin, or the code exception (`resolver_review` → `@plan`);
5. the config default (`omp.default_model`, shipped as `@task`);
6. nothing, so no `--model` is passed and `omp`'s own slots apply.

The stream table is written by hand, and a guard test asserts its union equals the stage registry's
key set exactly once each: production `discovery`, `fit`, `preprod`, `inclusion`; support `backlog`,
`researching`, `authoring`, `verifying`; no stream `troubleshooting`, `updates`, `watch`,
`resolver`, `resolver_review`. The reviewer's independence is a separate agent session, not a
separate model, so any slot choice — including one shared with the resolver — saves and resolves.

The dropdown list is `omp`'s own slot table (`omp config get modelRoles --json`), offered as
`@name` and labelled with the concrete model, cached twelve hours with one refresh endpoint that
the page, the command line, and the terminal screen share (a failed query is surfaced, and saving
still works). A write refuses an unknown key, stream, or step by name, an empty value, and a slot the
catalog does not list. `GET`/`PUT /api/roles` and
`POST /api/roles/refresh` back the page; `autofactory roles --set default=…|track.k=…|stage.k=…`
is the command line, and `/api/status` carries `budgets_configured`.

#### Headless watch (`watch/`, `scheduled.py`, schema v16)

The `watch` scheduled task (300 s, 300 s timeout, due at startup) runs one deterministic pass; it
is not gated on the dispatch pause. `watch/handler.py` builds a plain snapshot from the store, the
state files, the run ladder, the log reader, and the resolved role settings, then
`watch/detectors.py` evaluates twenty-one pure rules over it:
`stalled_item` (active, no open run, no gate, 20 min), `dead_run` (evidence verdicts only),
`repeat_failure` (stage + error class + first-line hash, 3 in 6 h), `loop` (one stage 3 times in
6 h without a terminal state), `orphan_lease` (terminal/missing item, or expired and held empty),
`stray_pause` (non-deploy pause, or a deploy drain older than 30 min), `deploy_drift` (deployed
head behind origin for 30 min), `cadence_broken` (`next_run_at` before its own failure, 3
consecutive failures, or disabled while due), `aged_gate` (owner gate older than 24 h, report
only), `capacity` (queue depth against online runners, informational) and
`shared_checkout_off_main` (the operator's shared clone left off main, critical when dirty;
`[watch] shared_checkout_path`, default `~/src/sparkrun-recipe-registry`, read with bounded
`git -C` calls and never written). Being behind origin is carried as evidence (`behind_by`) and is
never a trigger: a clean checkout on main is not a finding at any distance behind. Dirt means
tracked changes only (staged, unstaged, deletions, renames); untracked scratch is counted as
`untracked` evidence and never changes a severity. The same read feeds `shared_clone_dirty`: one
warn naming the count and the first three paths once tracked dirt has outlived 10 min, the first
sighting kept in `<state_dir>/shared-clone-dirty.json` and cleared on a clean clone (a dry run
reads the stamp and never writes it). `dirty_teardown` reads each boot's recorded
before/after (`output.teardown`: survivors, port holders, unverified ranks) and the node probes'
`running_containers`, naming the exact containers and ages: informational inside the 5 min stop
window, critical past it. The discovery stage is the operator's holding queue and is
never a stall. A deliberate state is not a defect: an `actor=operator` pause raises nothing, and
every `stalled_item` candidate is withheld while the scheduler is paused; both appear as
`suppressed` counts (`operator_pause`, `scheduler_paused`) in `last_detail`, `watch run` output
and the report JSON, and return after a resume. A deploy-actor pause is informational while
`<state_dir>/deploy-in-progress.json` names that pause (its `fence_at` within 120 s of the pause)
and the marker is inside the drain bound it carries; with no marker, or past the bound (reason
`deploy exceeded its drain bound`), it is critical. A drain fence with no recorded actor is a
warning. Evidence carries the actor, reason, age, marker age and drain bound. `flaky_gate` reads the GitHub Actions API (one runs query per head sha, at
most five heads per pass, `per_page=20`, the same `gh` token path) and reports a `warn` per
distinct (job name, test id) whose job failed or was cancelled and then succeeded for the same
head; an API failure logs as no evidence, never a finding. Three configuration notices close the
list, all inert (never repaired, never escalated, never a model call): `role_default_fallback`
(one standing warning per missing role setting — a stream row while any of its steps falls through,
then one per streamless step; eight on a fresh install, each naming the generic default, and none
for a step inheriting a configured stream), `role_default_missing` (informational, one row per
worker that resolves to no slot at all), and `stage_budgets_unconfigured` (informational, one row
while no `[omp.stages.<name>]` budget is written). An operator silence is a file, not a
schema: `<state_dir>/watch-suppressions.json` maps a finding key to
`{until, reason, actor, added_at}`, edited by `autofactory watch suppress|unsuppress|suppressions`
(atomic write, mode 600). The pass reads it once, prunes expired entries with one log line, never
auto-extends, keeps the key out of severity, counts it as `suppressed: operator_ack`, and keeps
the candidate's evidence in `report.json`. A pause fences watch-created work too: `escalate_finding` still opens the resolver pair, queued with a `watch.escalation_deferred` reason `scheduler_paused`, and a pause that lands mid-turn defers triage with `troubleshooting.deferred` instead of starting it.

`watch/evidence.py` reads a run strongest-first: the live exact-name container probe, the run's
`run.heartbeat.jsonl` (node, container, serve, io, tail, exit, `probe_t`; `state`/`tail` are the log
channel, not boot death), the serve-child probe, the launcher pid (only with no container and no
serve child), non-log forward progress (item transition, run row, receipt), and the node's own
earlyoom syslog for the boot window. A live container running on every rank is never death from
absence or a stale heartbeat frame; heartbeat `ctr`/`serve` state is used only when the frame is
fresh (`[watch] heartbeat_fresh_s`, default 180 s) and the live probe cannot contradict it. A
deliberate teardown (`stage_runs.finalizing_at`, set by the executor before teardown, or the run's
own receipt) is `quiet` for `[watch] finalize_grace_s` (default 600 s), then `dead` if the finalizer
never finished. Two consecutive live-probe scans with no container on any reserved node are `dead`
only once the container has been seen; `exited` containers on every rank are `dead`; a run never
seen is `unknown` and after `[watch] absence_grace_s` (default 900 s) becomes `never_appeared`. A stage row names its receipt's `run.log` even when the live artifacts sit one level
deeper — `legs/<leg>/` for a perf boot (the newest leg is the one read), beside a `receipt.json` for
a verification boot — and the row's own path may never exist. A silent log with a live probe is
`quiet`; a live child that moved neither log nor any rank's io across the 150 s boot-silence band
(`[watch] boot_silence_s`; `io` is read from two heartbeat frames, so an unmeasured counter fails
closed and never stalls a run) is `stalled`; a readable earlyoom `sending SIGTERM to process …`
naming the engine turns the keep-alive's
`Up (healthy)` into `dead` with `oom_verdict: earlyoom` and the matched line, while an unreadable
syslog is a rung (`earlyoom=unreadable`), never a kill. Two consecutive scans that find the run's
container on none of its reserved nodes are `dead`, but only once the container has been seen (a
`found` scan or a heartbeat frame with it up); a run never seen is `unknown`, and after
`[watch] absence_grace_s` (default 900 s) of running it is the `never_appeared` warning instead — the
pre-container window never preempts. A run no rung can resolve is `unresolvable`
with a coverage warning. `quiet` and `unresolvable` are never `dead`, and silence alone never fails
a run.

`watch/logs.py` is the only place the pass touches a file or a subprocess: it reads the last
256 KiB of each run artifact under `receipts/**/run-*/` (24 h mtime window, benchmark consoles
capped at 64 KiB, 12 MiB per pass) and the daemon's ERROR/WARNING lines from
`logs/autofactoryd.log` and `journalctl --user -u autofactory.service`. The fatal test is
`watchdog.SERVE_FATAL_RE` gated to its strong shapes, and a signature whose text carries download
context gets `models.classify_download_failure`'s verdict. A missing directory, an unreadable file
or a failed journal is a source note in `report.json`, never a finding, and an exhausted budget
scans fewer files instead of failing the pass. Four rules read that snapshot: `log_run_fatal`
(open runs climb by class; a terminal run whose recorded failure never named the line is `info`,
one it named is withheld as `run_outcome_recorded`), `log_signature_recurring` (one signature in
3+ runs in 6 h, `critical` at 10+, withheld as `window_accounted` when every run recorded it),
`log_daemon_signature` (3+/20+ daemon ERROR/WARNING lines in the window), and `log_source_stale`
(the daemon file stopped while the journal kept receiving lines).

Findings persist in `watch_findings` (schema v16) keyed by
`sha1(detector|subject|signature)[:12]`, with `state` (`open|quiet|repaired|escalated|stale|closed`),
first/last seen, the action and its resolver pair id. A key that stops firing closes; a changed
signature opens a new key. `watch/repairs.py` is a closed list — `requeue_item` (no gate, no open
run, not already queued), `fail_dead_run` (evidence `dead` or `stalled` only), `fail_fatal_run` (an
open run whose own log carries a fatal line), `clear_orphan_lease` (item terminal/missing, or
expired with no workload; never a fence) and `fail_cadence` (next run before the recorded failure).
Before acting, the two run-failing repairs re-read the fresh run and item, require the run still
open and owning a running item, re-run the evidence ladder (`fail_dead_run` accepts only `dead` or
`stalled`), and use a fresh held lease. A finished stage run is immutable (`finish_stage_run`
refuses a status change; same status is idempotent), so a repair racing the runner refuses instead
of overwriting a `succeeded` run; the only correction is an explicit audited `reclassify_stage_run`
(`failed` to `interrupted` for shutdown or interruption repair). Requeue is a CAS transition on
the fresh item. They stop the
recorded boot through the executor's own launcher-stop plus scoped `sparkrun stop` and
zero-survivor re-probe, then release the lease only when no container survived; a stop they cannot
verify leaves the lease to the orphan-lease repair and rides the failed run's `output.teardown`.
Every applied repair writes its evidence to the event
log. Repairs are off in the scheduled task until a live report-only pass is
compared with the thread that motivated it. On an explicit acting pass with an `omp` runner, the
four repairable detectors instead get one bounded decision turn each (`watch/decisions.py`, prompt
`prompts/watch.md`): the model may pick the finding's one allowed repair or decline, and the repair
still checks its own precondition and may refuse. The answer is validated strictly
(`finding_key`, `action`, `reason`, `evidence_keys`, `confidence`; anything else refused), and the
row-specific checks — the key names this row, the action is the one its detector allows — refuse a
foreign answer without repairing. A decline, a bound kill, or a refusal leaves the row open and the
existing two-agent escalation applies. Each call is a `run_kind='watch'`, `stage='watch'` stage run
on the finding's work card, finished with its cost, model and provider and the decision in
`output`; a finding with no work card (a scheduled task's cadence, a lease whose item is missing)
keeps the deterministic allowlist, which spends nothing. Bounds come from `[watch.decisions]`, never
a count: `timeout_s` and `budget_usd` per decision, `pass_budget_usd` per pass. A pass reserves one
worst-case decision before spending on it and stops before the next row when the remainder cannot
pay one more, recording
`decisions_stopped: "pass_budget"`, the amount spent and the rows left. A decision over time or
money repairs nothing, keeps the row open, and records which bound was hit on the run and on the
finding row. The timer never decides: `apply_repairs=False` makes zero calls and spends nothing.
The findings report is written before the loop so the decision turn reads the pass it is judging.
Everything else opens one resolver pair per finding key (`watch:<key>` family,
turn ceilings from `[resolver]`, `structural_change` untouched). A never-started pair retires with
its finding; once a turn has started the pair owns closure (`_anomaly_clear` ignores `watch:`
families, which the daemon's four triggers cannot speak for), so a log signature merely aging out
of its window cannot abort a live case. Every pass writes
`sessions/watch/<run_id>/{report.json,run.log}` and rewrites `sessions/watch/latest.json`
atomically, so a consumer that is not a browser never scans run directories.
`autofactory watch run [--dry-run|--apply]`, `watch findings` and `watch escalate <key>` run
in-process against the live store with the same runner and live role store the daemon builds, so
`--apply` can decide; `GET /api/watch?state=` and the read-only Watch page list
findings and expose run-now and escalate.

#### Recipe-updates census (`pipeline/updates.py`, `tools/recipe-updates.py`)

The daily `recipe-updates` scheduled task (86400 s, 3600 s timeout, due at startup) fetches
the open issue labelled `pin-drift` via `gh` (the workflow creates or updates that single issue on
every non-apply run, including a clean exit 0 report), stages its body at
`<state_dir>/updates/<run_id>/pin-drift-issue.md`, and runs `tools/recipe-updates.py` from the
daemon's own tracked tree into `<state_dir>/updates/<run_id>/` (`report.json`, `report.md`,
`agent-context.json`). Checks A–C and G's upstream signals come from the issue's sweep tables
(the workflow's `refresh-sweep` output) instead of re-probing every registry; a missing or
malformed issue or an exit-2 sweep fails the task with `pin_drift_issue` and no agent turn.
Checks D–G still run locally/against upstream, with a `coverage` entry per check; exit 2 (a
check could not run) fails the task with `phase: deterministic` and no agent turn,
while exit 1 (findings) proceeds, so a partial census is never claimed as clean and a dirty
one is not a failure. Findings are deduped by `sha1(check_class|recipe_path|observed_identity)`
and landed as `source=maintenance` cards carrying `spec.updates` (key, update kind, severity,
recommendation/decline reason, evidence, proposed change, expected delta, run id, the
deterministic finding). Check D scans the repo a recipe actually serves: for a flare-glp arm
that is `flare_glp.source.repository`, not the top-level `model:` runtime-cache leaf, and the
finding reason names the observed child repo. A triggered pin with a resolved old -> new diff lands queued at
`stage=intake_repin`, where the re-pin pass promotes it when its target is a recipe YAML.
A maintenance-source finding (quant, lint, route, or a pin whose target is a mod script or
other non-recipe file the re-pin lane cannot validate) maintains a shipped card's health
and is kept work: it lands queued at `support/backlog` with
`spec.updates.routed = {to_track, to_stage, reason, at, by}` for the support dispatcher;
reconcile routes any legacy re-pin card with a non-recipe target there once
(`not_a_recipe`). A pin finding with no resolved diff has no dispatcher to resolve it,
so it lands already `stage=retired, status=retired` with
`spec.updates.verdict = {code: needs_agent, reason, at, by}` and its key stays closed for
dedupe so the next census never re-cards it. Landing skips a key an open item or a
retired-at-ingest card already carries, an arm whose filename is in `attic/`, a recipe
that already carries the observed pin (a peer repin between report and landing) and a
quant child the tree or an item already tracks. The top fifteen findings go to one `updates` stage turn ($0.50/600 s,
`read` + `web_search`, at most ten nominated fetches); a failed turn lands every finding
unreviewed with the error on the task row, never dropped. `last_detail` carries `findings`,
`landed`, `routed`, `retired`, `skipped`, `suppressed`, `unreviewed` and the agent cost.

#### Spend budget (`spend.py`)

The ledger is `stage_runs`: each finished stage turn records omp's own `usage` cost, token counts
and — since schema v13 — the `model`/`provider` the turn reported in its first assistant
`message_start`. Discovery turns are events only (no stage-run row), so discovery spend is not in
the ledger and never appears in a budget total. Everything below is derived from those rows plus
`leases` and approved gates; no price table exists in the tree.

- **Window:** half-open `[start, end)` in UTC — daily 00:00, weekly Monday 00:00, monthly 1st
  00:00. Measured spend is the sum of `cost_usd` for runs whose `started_at` falls inside, plus
  node-hours (time × node count) for leases that carry an `item_id`, converted only when the
  operator sets `node_hour_usd` (default 0).
- **Attribution:** run → item → `track:<production|support>`; run columns → `model:<id>` /
  `provider:<p>`; an approved owner gate → `class:<decision_class>` with its declared
  `details.cost_usd`, resolved inside the window. Committed (approved, declared) is reported
  beside measured spend as `class_committed` and is never added to it.
- **Settings:** `<state_dir>/spend-budget.json` (`version: 1`, monotonic `revision`,
  `updated_at/by`, `window`, `total_usd` null = unset, `thresholds`, `pause_classes`, `limits`,
  `node_hour_usd`, `item_default_budget` (null = the `[budget]` config fallback)). Missing file or
  null total = no budget, no behavior change. Malformed or an
  unknown version keeps the last good document (mtime/size re-read), surfaces `file_error`, and
  refuses writes; every accepted write bumps the revision. The API appends
  `spend.budget_updated` with before/after (the file, like `gate-autonomy.json`, is
  reconstructible from that event).
- **Enforcement:** `autonomy.resolve_owner_gates(..., budget=...)` is the one gate choke point; the
  budget can only suppress, never enable. `warn` paints the band and records one
  `spend.budget_tier` per window; `pause` keeps the configured spend-bearing classes' gates
  pending with a stable deduplicated skip reason; a `class:<c>` limit keeps a gate pending when
  the declared cost would cross the limit. `stop` refuses new dispatch in `scheduler._limit_skip`
  as `at_spend_budget` (and a track over its limit as `at_spend_limit:<track>`) after the
  merge/repair early returns, so the mechanical lanes and running work continue. The scheduler
  reads the budget once per tick and hands the same snapshot to the gate pass and dispatch;
  scheduled discovery refuses once per window under a stop (`discovery.scheduled_skipped`) while
  operator-triggered discovery still runs. `health` reports queued items under a stop as
  `spend_budget_reached` (never starved) and names the stop in the banner.
- **Projection:** `spent / elapsed_fraction`, reported only once at least 10% of the window has
  elapsed. Money is aggregated through `Decimal`; `node_hours` is time × nodes.
- **Surface:** `GET /api/spend` (always 200; `configured: false` when unset) returns the state,
  stored document, attribution and inline-SVG geometry; `POST /api/spend/budget` validates and
  writes; `POST /api/spend/backfill` / `autofactory spend backfill [--since]` fills empty
  model/provider from each run's transcript (idempotent, never automatic). The board band appears
  after the header on every page and the Budget page holds the graph, status, settings form,
  scope limits and the shared decision-class panel.

#### Resolver cases (`resolver.py`)

An anomaly the routine triage loop structurally cannot fix opens one support-track case item
(`spec.resolver_case`): a tier-3 technical gate older than `grace_s`, a blocked item stuck at a working
stage with no gate/live run/deploy wait for `stuck_s` (operator-parked holds are excluded), one
`(stage, error_class, signature)` failing
`repeat_n` times since the last success, or one `(stage, error_class)` on two distinct items in 24 h.
The daemon computes the key (`tier3:*`, `stuck:*`, `sig:*`, `sys:*`) and the family
(`<stage>:<error_class>`); same-key/same-family cases dedupe hourly, a wrong-diagnosis successor gets
an `-r<n>` id and cites its predecessor, and a turn-ceiling-exhausted predecessor is
never restarted automatically. A resolver turn clones at the recorded `base_sha`, reads `case.json`,
bounded log tails and a read-only `db-snapshot.db`, and must return a diagnosis, verification commands
with exit codes, `not_fixed`, rollback and a unified diff (≤200 KiB, ≤50 files, no binary, no path
outside the repo, never `autofactory/state`), all keyed to the daemon's `base_sha` and anomaly key.
`db-snapshot.db` is queried through the staged `.resolver/bin/resolver-db` (`resolver_db.py`), which
opens only that snapshot immutable read-only and returns bounded JSON for schema, item, gate,
event, run, case and single-statement SELECT/EXPLAIN lookups while refusing writes, ATTACH,
PRAGMA mutations, multi-statement SQL and any other path; the reviewer workspace stages the same
tool. A
fresh process with only the patch, logs and verification runs the fixed rubric on the separate
`resolver_review` model role and must report its own session id; a review that reuses the resolver's
session is refused, while a shared model is allowed. An agreeing vote opens the owner gate with both
session ids and the models the runs actually used, and any non-agree vote,
insufficient evidence, apply failure or tampered patch starts iteration n+1 with the findings, the
previous outcome and a nudge. Money and time are fixed per turn at $5.00 and 14400 s; the iteration
variable is the turn allowance (`20 x 1.5^(n-1)`, cap 200). The prompt and `case.json` carry the
ceilings and the remaining turns; the runner counts `turn_end` events and fails the turn past the
allowance (omp exposes no turn cap, so the model-visible countdown is a prompt-level approximation).
A case whose trigger no longer holds (gate approved, item retired) closes as
`resolved`/`anomaly_cleared` without a turn. A `not_fixable` verdict retires the affected
work and records `resolver.no_fix` once; a retired case is terminal on later sweeps. A turn-limit stop gets one tool-free
finish turn, and its transcript usage is recorded as real spend. The only owner
escalation is a turn that exhausts its own $5.00 or 4 h ceiling: that opens the tier-3
technical escalation with every iteration's verdicts and the turn ceilings. Approval applies through the normal branch -> PR -> merge-job lane (never a
resolver merge); the case closes `verified` only on deploy evidence, otherwise `regressed` after 24 h.
`structural_change` is a `high` risk decision class, default off; `gate_decision` refuses to
auto-approve it unless the review agrees, the sha is 64-hex and `on_approval` is present; the
reviewer's independence is enforced earlier, at spawn, as a separate agent session.
`parse_autonomy` accepts a top-level `"resolver"` kill switch (default on);
`POST /api/gates/autonomy {"resolver": false}` flips it.

Automatic troubleshooting: on a stage failure `_settle` transitions `running → troubleshooting`, builds
a defensive evidence manifest (item, stage-run id, `exec_status`/`exec_detail`, receipt reasons, log and
transcript paths, prior actions, bounds), and runs one bounded `omp` triage turn. The strict action is
`retry` (same stage), `reassess` (1-5 exact workspace edits and an earlier `target_stage`), or
`escalate`. The daemon applies edits inside a disposable workspace clone; the agent never writes the
registry tree. Retrying an identical error signature is refused. Every automatic event
(`troubleshooting.started`, `.action`, `.escalated`) and any gate opened by triage carries a distinct
actor (`[troubleshooting].actor`, default `triage-agent`), never `operator`; the operator
`stop-troubleshooting` action keeps the human actor. Bounds are config-tunable:
`[troubleshooting]` `actor`, `max_attempts` (3), `max_reassessments` (2), `episode_deadline_s`
(7200), `dispatcher` (`inline` only; `pool` is refused as unimplemented).

Unresolved gates (`status IN ('pending', 'deferred')`) block any stage advance (except retirement) and block transitioning an item to `queued`, `running`, or `done`.

## Configuration Contract (`autofactory/config.py`)

Operator configuration resides outside the tracked git tree in `~/.config/autofactory/` (overrideable via `AUTOFACTORY_CONFIG_DIR`) and fails closed on missing files, malformed TOML, unknown keys, wrong types, or unsafe paths:

- **`config.toml`**:
  - `[server]`: `host` (default `127.0.0.1`), `port` (default `8420`), `health_cache_s` (default `5`; accepted but ignored: the background supervisor publishes a health snapshot each tick, requests always serve the last one with `computed_at`/`cache_age_s`, and `?fresh=1` on `/api/status` or `/api/health` is the only forced sweep).
  - `[paths]`: `repo_dir` (required existing directory), `state_dir` (default `~/.local/share/autofactory`; refused if inside `repo_dir`). Derived paths: `factory.db`, `workspaces/`, `receipts/`, `logs/`, `sessions/`.
  - `[omp]`: `binary`, `default_model`, and per-stage `[omp.stages.{discovery,fit,preprod,inclusion,troubleshooting,backlog,researching,authoring,verifying,updates,watch}]` budgets (`model`, `max_cost_usd`, `max_time_s`; troubleshooting default $0.50 / 600 s; support defaults: backlog $0.25/300 s, researching $0.75/900 s, authoring $2/900 s, verifying $0.75/600 s; the updates review is $0.50 / 600 s).
  - `[troubleshooting]`: `actor` (default `triage-agent`; `operator` rejected), `max_attempts` (3), `max_reassessments` (2), `episode_deadline_s` (7200), `dispatcher` (`inline` only; `pool` is refused as unimplemented).
  - `[watch]`: `shared_checkout_path` (default `~/src/sparkrun-recipe-registry`); the
    `shared_checkout_off_main` detector reads its branch and dirty count and never writes.
    `[watch.decisions]` bounds one decision turn and one acting pass: `timeout_s` (900),
    `budget_usd` (0.25 per decision), `pass_budget_usd` (1.00 per pass); unknown keys, a
    non-positive bound, or a pass budget below one decision refuse service start.
  - `[scheduler]`: `poll_interval_s`, `fleet_probe_ttl_s`, `discovery_interval_s` (accepted but ignored; the `discovery` scheduled task is the scout stage and the sole sweep driver), `max_parallel_runs`, `pool_capacity` (64; the worker pool size and live-cap ceiling, refused below `max_parallel_runs`), `max_retries`, `retry_backoff_s`, `lease_ttl_s`, `[scheduler.priority_models]`, `support_dispatch` (default true), `support_max_runs` (1), `support_starvation_s` (900), `support_max_episode_cost_usd` (10), `support_verification_boot` (true). The legacy `[scheduler.intake]` (`enabled` false until a human turns it on, `per_tick` 1, `per_day` 8, `max_in_flight` 8, `kinds` = `model`/`runtime`/`combo`/`repin`/`maintenance`, `min_age_s` 3600; unknown or `merge_pr` kinds are refused) is still parsed one release, then split into the stage-policy store at startup and removed from the file; the live policies are `<state_dir>/stage-policies.json` (`GET`/`PUT /api/discovery/track`, `autofactory track show|set`). `[scheduler.repin]` (`per_tick`, `per_day`, `max_in_flight`; `0` = no ceiling and the shipped default, so promotion is budget-driven — it stops when the spend budget's remaining money cannot cover the next item's expected cost, or is unknown; a negative, a per-tick above a non-zero per-day, or an unknown key is refused rather than clamped, and each ceiling also has one env override — `AUTOFACTORY_REPIN_PER_TICK`, `AUTOFACTORY_REPIN_PER_DAY`, `AUTOFACTORY_REPIN_MAX_IN_FLIGHT` — which wins over the file) seeds the `intake_repin` policy only at first store creation; afterwards the store is the authority and `/api/status` and a `cap_in_flight` refusal report its values with their source. Set `support_dispatch=false` to disable support dispatch without touching the production pipeline.
  - `[gates]`: `[gates.auto_approve]` per-type initial defaults (`post_fit`, `license_unlock`, `asset_acquisition`, `ship_or_retire`, `failure_triage`; missing entry = `true`); the live switch is `<state_dir>/gate-autonomy.json`. Unknown keys/types are refused.
  - `[sparkrun]`: `binary`, optional `home_override`.
  - `[github]`: `remote`, `base_branch`, `branch_prefix`, `gh_binary`.
  - `[resolver]`: `turn_cost_usd` (5.0), `turn_time_s` (14400), `turn_start` (20), `turn_growth`
    (1.5), `turn_cap` (200), `grace_s` (900), `stuck_s` (3600), `repeat_n` (3); a turn exhausting its
    own $5.00 or 4 h ceiling is the resolver's only owner escalation.
  - `[gc]`: `enabled` (true), `interval_s` (3600, floor 60), `pr_card_grace_s` (3600),
    `receipt_grace_s` (86400), `shipped_card_grace_s` (10800), `dry_run` (false). The interval and the
    initial enabled flag seed the `gc-sweep` row once; the row is the operator's afterwards. Unknown
    keys/types are refused.
- **`fleet.toml`** (refused if located inside `repo_dir` so cluster addresses can never be tracked):
  - `[cluster]`: `name`, `ssh_user`, `head_node_id`, `remote_stage_dir` (default `~/.local/share/autofactory-stage`; refused if pointing to `/`, `~`, or `sparkrun-recipe-registry`), `beegfs_mount`, `beegfs_hf_hub`, SSH timeouts/keepalives, optional `ssh_identity_file`, optional pinned `sparkrun_home`.
  - `[[nodes]]`: non-empty list of unique `node_id` / `host` entries; rejects leading-dot shorthand aliases (e.g. `.30`), enforces exactly one node with `role = "head"` matching `cluster.head_node_id`, and defaults `memory_risky_exclude = true` on the head node.

## SQLite WAL State Store Contract (`autofactory/db.py`, `autofactory/models.py`)

`FactoryDB` manages thread-local SQLite connections (`isolation_level=None`) with `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, `PRAGMA synchronous=FULL`, `BEGIN IMMEDIATE` write serialization, nested `SAVEPOINT` support for multi-step atomicity, and versioned `schema_migrations`.

### Tables and Enforced Invariants

| Table | Purpose | Structural Invariants Enforced at DB & API Layer |
|---|---|---|
| `items` | Work items across both tracks (production five-stage, support four-state) | Strict enum `CHECK`s; `node_cost BETWEEN 1 AND 6` and `tp * pp = node_cost`; `estimate_h > 0`; optimistic concurrency `version` column with CAS (`expected_version`, `expected_stage`, `expected_status`); IDs disjoint from `gates`; `dismissed_at` (v15) hides a terminal card from every board query and is cleared by `undismiss_item` |
| `dependencies` | Directed acyclic blocker graph (`blocker_id -> blocked_id`) | `CHECK(blocker_id != blocked_id)`; `ON DELETE CASCADE`; write-time recursive CTE check + SQLite `BEFORE INSERT` trigger (`trg_dependencies_no_cycle_insert`) rejecting direct and transitive cycles; `BEFORE UPDATE` immutability trigger |
| `gates` | Human approval & escalation requests | `item_id REFERENCES items(id) ON DELETE CASCADE`; triggers blocking gate-on-gate `item_id` and item/gate ID collisions; partial unique index `idx_gates_unique_unresolved` enforcing at most one unresolved (`pending`/`deferred`) gate per `(item_id, gate_type)`; CAS preventing double resolution |
| `nodes` | Fleet inventory & cached probe telemetry | Synced from `fleet.toml` preserving live `health`, `mem_avail_pct`, `beegfs_ok`, and `running_containers_json` |
| `leases` | Atomic multi-rank reservations & permanent fences | `CHECK` binding `purpose='fence' <=> permanent=1 AND expires_at IS NULL`; fail-closed overlap check blocking acquisition against any unreleased lease (live, fenced, or expired-unreaped); production fences require `forced=True` to release |
| `reservations` | Pending fleet claims above ordinary dispatch | `node_ids_json` (explicit set) or `node_cost * count`; `lease_ids_json` records each incremental hold; rank is `node_count DESC, requested_at ASC, id ASC` (total order); TTL expiry releases unlaunched holds and leaves boot-held leases to the verified reaper |
| `fence_audit_log` | Permanent record of every fence/unfence action | `BEFORE UPDATE` and `BEFORE DELETE` triggers enforcing strict append-only immutability |
| `fence_gaps` | Booked windows in which a fence's nodes may be handed to queued work (schema v23) | Absolute anchor `start_at`/`end_at` plus optional weekday recurrence (`weekdays_json`, `recur_start`/`recur_end`, `timezone`, `recur_until`); one live schedule per fence via a partial unique index, and `state`/`window_*`/`last_error` record the lifecycle; a gap lifts its fence only while `state='open'` inside a window |
| `fence_gap_audit` | Append-only record of every gap lifecycle step, loan and missed window | `BEFORE UPDATE` and `BEFORE DELETE` triggers enforcing strict append-only immutability |
| `stage_runs` | Per-attempt execution ledger (`omp`, `ssh_exec`, `git_pr`; `run_kind` `stage`/`triage`/`watch`; `stage` covers production and support stages plus the `watch` decision stage) | Records attempt number, status, cost (`cost_usd`), token counts, the omp `model`/`provider` attribution, output JSON, log path, and error taxonomy; triage turns are addressable rows with `run_kind='triage'` and a live transcript path; a watch decision is a `run_kind='watch'`, `stage='watch'` row on the finding's work card, priced and attributed, so the pass spend is in the money record; v8 widened the `stage` CHECK so support turns and support triage are recorded, and the same guarded rebuild widens it once more for `watch`; v13 adds `model`/`provider` (empty on old rows, filled for new turns) and `idx_stage_runs_started` for windowed spend queries. No card may hold the `watch` stage: `TRACK_STAGES` omits it and the items `CHECK` refuses it |
| `scheduled_tasks` | In-daemon periodic work (handler key, interval, timeout, last outcome) | `interval_s >= 60`, `timeout_s > 0`, `failures >= 0`; `claim_holder`/`claim_proc`/`claim_started_at` take the row in one `BEGIN IMMEDIATE` transaction; a live process signature is never displaced, a dead one is recovered at startup with `next_run_at=now` |
| `receipts` | Performance Assessment measurement artifacts | Links `item_id`, `stage_run_id`, hosts, task ID, image digest, model revision, TTR, boot/OOM verdicts, structured throughput/quality/metrics payloads, and field-verified `measured` flag |
| `watch_findings` | Persisted headless-watch findings (schema v16) | `key` is `sha1(detector\|subject\|signature)[:12]`; `severity` and `state` are strict `CHECK`s; a repeat sighting updates one row while `first_seen` stays, and a changed signature opens a new key |
| `events` | Monotonic audit log and SSE event backbone | `AUTOINCREMENT` cursor for `/api/events`; `BEFORE UPDATE` and `BEFORE DELETE` triggers enforcing append-only immutability. The single audited exception is `FactoryDB.prune_events`: inside one transaction it drops the delete trigger, deletes `%.progress` volume rows (and older non-protected rows only when asked), recreates the trigger from its own `sqlite_master` text, and appends an `event.pruned` audit row. Gate, item lifecycle, `stage_run.finished`, receipt, lease/fence, `scheduled_task.*`, `deploy.*`, `gc.*`, triage/discovery lifecycle and `event.pruned` rows are never pruned |

## Retention and dismissal (`autofactory/gc.py`)

The `gc-sweep` scheduled task owns both levers; it runs on the same machinery as `deploy-check` and
is not gated on the dispatch pause (it deletes nothing live).

- **Cards are dismissed, never deleted.** `items.dismissed_at` is one nullable timestamp;
  `list_items`/`list_shipped` append `dismissed_at = ''` unless asked, so every board surface
  (DAG, Shipped, Support, Receipts, `/api/graph`, `/api/export` counts) drops the card from one
  place. `/api/items?dismissed=1`, `POST /api/items/{id}/undismiss` and the JSON export opt back in.
  A dismissal is emitted as `gc.item_dismissed` with the rule, basis timestamp and window.
- **Receipts are deleted two-phase.** A receipt row is deleted only when its owning item is
  `retired`, every stage run of that item is finished, no tracked file outside
  `attic/*/RECEIPTS.md` cites its `rcpt-…`/`run-…` id, its `receipt_dir` resolves inside
  `<state_dir>/receipts`, and `item.updated_at + [gc] receipt_grace_s` has elapsed. The artifact
  tree may only be unlinked after the row is gone, inside the receipts root, and never while an
  unfinished stage run logs into it. A still-shipped arm (its recipe file is in `recipes/`) keeps
  its receipts regardless of age — lane READMEs cite them.
- **The digest is the write-before-delete contract.** The sweep appends one line per receipt
  (id, item, run, date, verdict, key numbers) to `attic/<lane>/RECEIPTS.md` in a PR on
  `autofactory/gc-receipts`, and persists each line's sha256 in `<state_dir>/gc-sweep.json`. Only
  after `gh pr view` reports `MERGED` does it `git fetch <remote> <base>` and compare every stored
  line and hash against `git show FETCH_HEAD:<path>`; any miss writes `gc.refused` and deletes
  nothing. One digest is open at a time; the sweep never merges its own PR.
- **Blast radius.** Irreversible: a purged receipt row and its artifact tree. Surviving: the digest
  line, `receipt.recorded` and `gc.receipt_purged` events, `stage_runs`, the item row, and the PR.
  Lineage stays recoverable; the artifact bytes do not. Dismissal is fully reversible. No
  `stage_runs`, `gates`, `leases` or `fences` row is touched.

## Module Contracts Across Delivery Steps

| Module | Step | Owns | Does Not Own |
|---|---:|---|---|
| `models.py` | 1 | Typed dataclasses, enums, allowed stage transitions, exception hierarchy | SQL or I/O |
| `config.py` | 1 | Fail-closed TOML loading (`config.toml`, `fleet.toml`) and path/host safety checks | Live SSH or DB state |
| `db.py` | 1 | SQLite WAL schema, migrations, transactions, CAS, track-aware transitions and reassessment, item `source`/`shipped_at`, 7-day Shipped retention queries, DAG queries, gate/lease/audit invariants | Scheduling policy or remote execution |
| `gates.py`, `autonomy.py` | 1 | Gate classification/delegation lifecycle; per-type and per-decision-class owner-gate autonomy (switch file, fail-closed resolver, audited switches; the resolver composes with the spend budget as a suppress-only layer) | Scheduling policy or remote execution |
| `spend.py` | 4 | Spend ledger windows: `spend-budget.json` store, measured/committed state, scope limits, node-hours, projection, SVG geometry, explicit transcript backfill | Pricing guesses, LLM calls, or direct dispatch |
| `watch/*` | 7 | Evidence ladder, the log reader, twenty pure detectors (sixteen board, four log; three of the board rules are inert configuration notices), the four allowlisted repairs, the decision turn, the pass handler (dedupe/close/repair/decide/escalate), per-run reports and `latest.json` | Dispatch, resume, retirement, budgets, gates, repository edits, deploy, arming |
| `containerbuild.py` | 1 | Executable container builds: anonymous registry discovery/reuse, one leased free node, arm64 `docker build`/push from the item branch, public visibility + missing-scope diagnosis, anonymous pull probe, digest pin and build receipt | Build recipes or mutate the registry's contents beyond visibility |
| `ssh.py` | 2 | Non-interactive batch SSH execution (`no_probe` isolation) and `tar`-over-SSH bundle/receipt transfers | Cluster scheduling decisions |
| `fleet.py`, `guardrails.py` | 2 | Live Docker occupancy, `ss` port checks, BeeGFS residency, `sparkrun daemon status/resources` dead-owner claim reconciliation, `.30` waiver proof | Writing leases or launching jobs |
| `leases.py` | 2 | Fleet placement policy over `db.py` leases and the reservation priority queue: incremental reservation fulfilment, `.30` exclusion/waiver enforcement, heartbeat renewal, crash-recovery reap ordering | Running benchmarks |
| `watchdog.py` | 2 | Native Python boot watchdog (`loading`/`dead`/`no_probe`/`stalled`/`earlyoom`), `--require-inference`, pre-stop serve-log harvest | Launching or scheduling items |
| `executor.py` | 2 | Per-run SSH bundle staging, preflight, `sparkrun run`, exit/OOM capture, watchdog loop, verified all-rank teardown (bounded re-assert of task containers, API port, run-dir holders) + remote stage cleanup | Stage-machine transitions |
| `benchmarks/*` | 3 | Greenfield throughput (`is_context_prefill_phase == False`), eval (`contract`, `house`, `needle`, `bfcl`, `hard`), pooling, decision, media, two-pass cold/preheat/warm `working_conditions.py`, and field-verified `receipts.py` | Container lifecycle |
| `omp_runner.py`, `prompts/*.md` | 4 | Stage-scoped `omp -p --mode=json` invocation with allowlists, cost/time caps, incremental transcript writes, strict JSON schema validation | Git or SSH |
| `workspace.py` | 4 | Disposable `git clone --no-hardlinks` workspaces, local `sparkrun recipe validate --json` + `run -n` + hygiene checks, branch push, `gh` PR management | Pipeline orchestration |
| `pipeline/{discovery,fit,preprod,perf,inclusion,updates}.py` | 4 | Stage implementations, gate emission, retry/error-signature backoff, deterministic `perf` orchestration; discovery lands fresh candidates at `Stage.DISCOVERY` / `queued` and emits `discovery.*` stream events; `updates` runs `tools/recipe-updates.py`, one bounded review turn and §3's landing/dedupe into Discovery | HTTP serving |
| `runtime.py` | 4 | Composition root: pool, stage handlers, `_settle` invariant, discovery sweep landing/maintenance and live `discovery.*` stream events, startup recovery | HTTP serving |
| `scheduler.py` | 4 | Owner-policy priority weight calculation, dynamic pull-based multi-rank placement, gate enforcement, `unknown_exception` catch-all | Direct CLI/Web rendering |
| `gc.py` | 5 | Board dismissal and receipt retention: card candidates with rule/basis/window, receipt candidates with citation and shipped-arm guards, append-only `attic/<lane>/RECEIPTS.md` digest via one isolated-clone PR, merged-digest byte verification before any row or dir is deleted, `gc.*` audit events, the `gc-sweep` scheduled handler | Merging its own digest PR, board rendering, cluster execution |
| `api.py`, `webdjango/*`, `cli.py`, `logs.py`, `logdaemon.py`, `logwire.py`, `web/static/*` | 5 | `autofactoryd` daemon (Django ASGI on uvicorn), REST + SSE API, loopback logging daemon (channels, stdlib RFC 6455 WebSocket), board/admin pages, daemon log file + SSE tail, full-parity Terminal CLI (`autofactory/bin/autofactory`), zero-npm Web UI: work DAG (live blocker flow, card state/critical path and controls; Dagr `layout()` in `board-dagr.js` with the classic `graph.js` SVG as fallback), enqueue (track selector), lane form, and discovery log | Direct cluster SSH bypassing `fleet`/`executor` |

## Typed `omp` Stage Output Contracts

Every `omp` stage worker emits structured JSON validated before any DB or git mutation:

- **Discovery**: `{"candidates": [{"title", "kind", "model_repo", "model_revision", "runtime_name", "license", "quantization", "source_urls", "rationale"}]}`
- **Fit Assessment**: `{"fit": "yes|conditional|no", "target_lane", "node_cost": 1|2|4, "tp", "pp", "memory_risky": bool, "license_status", "license_notes", "estimate_h", "needs_download": bool, "needs_container_build": bool, "proposed_runtime", "rationale"}`
- **Pre-Production**: `{"recipe_path", "mod_paths": [...], "dockerfile_path": "", "model_repo", "model_revision", "notes"}`
- **Inclusion Assessment**: `{"recommendation": "ship|retire|retest", "target_lane", "readme_row_md", "readme_flags": [...], "footnote_md", "attic_reason", "summary"}`
- **Updates**: `{"recommendations": [{"finding_id", "recommendation": "recommend|decline", "update_kind?", "priority?", "proposed_change?", "rationale", "decline_reason?", "evidence_urls?"}]}` — unknown ids are warnings, a duplicate is a warning, an omitted finding lands unreviewed, `decline` requires a reason and `recommend` a proposed change

A support authoring turn's `requires` entry with `kind: "build"` is executable only when it names
`package`, `dockerfile`, `tag` and `recipe_path` (optional `build_args`, `context`, `min_free_gb`);
the gate holds the exact build, the deterministic executor runs it, and a requirement missing those
keys is refused with the missing names.

## Operator Surface Parity Contract

Both the board UI (`autofactory/webdjango/templates/` with assets in `autofactory/web/static/`) and the Terminal CLI (`autofactory/bin/autofactory`) speak exclusively to the `autofactoryd` REST + SSE API:

| Domain | REST / SSE Endpoints | CLI Subcommands |
|---|---|---|
| Live status & stream | `GET /api/status` (`?fresh=1` recomputes the health sweep instead of serving the cached one), `GET /api/health` (same `fresh`), `GET /api/events` (SSE; optional `entity_type` / `entity_id` filters) | `autofactory status [--watch] [--json]` |
| Queue & items | `GET/POST /api/items` (`?dismissed=1` opts past the dismissal filter), `GET/PATCH /api/items/{id}`, `POST /api/items/{id}/{retry,park,cancel,retest,promote,advance,reassess,dismiss,undismiss}`, `GET /api/shipped` (done items shipped in the last 7 days, newest first), `GET /api/gc/state`, `POST /api/gc/sweep` | `autofactory queue list\|add\|show\|priority\|retry\|park\|cancel\|promote\|advance\|reassess`, `autofactory gc status\|run [--dry-run]` |
| Lane registry | `GET/POST /api/lanes` | Web UI lane picker (dirs under `paths.repo_dir/recipes/` ∪ registered lanes ∪ item lanes; `POST` scaffolds `recipes/<lane>/README.md`, never overwriting, and registers the name) |
| Dependency & holder graph | `GET /api/graph` (single connected work graph: `source:discovery`/`source:operator`/`source:maintenance` nodes feeding their cards, `kind` on nodes and edges (`blocker` for dependency edges), nodes with `readiness` (`blocked`/`ready`/`shippable`)/`target_lane`/`critical_path`, leaf cards flowing into the `drain:shipped` **Shipped** drain; terminal `done`/`retired` items excluded), `POST/DELETE /api/dependencies` | `autofactory graph`, `autofactory queue deps add\|rm` |
| Approval gates | `GET /api/gates`, `GET /api/gates/{id}`, `POST /api/gates/{id}/{approve,reject,defer}`, `GET/POST /api/gates/autonomy` (report carries the `overview` rows) | `autofactory gates list\|show\|approve\|reject\|defer`, `autofactory autonomy [show] [--json]`, `autofactory autonomy set <key> on\|off`, TUI Autonomy screen (`a`) |
| Fleet, leases & fences | `GET /api/fleet`, `POST /api/fleet/probe`, `GET /api/fences`, `GET/PATCH /api/fences/{id}` (an edit changes only the recorded workload name, checks and commands, and audits before/after), `POST /api/leases`, `DELETE /api/leases/{id}`, `POST /api/fences`, `DELETE /api/fences` | `autofactory fleet status\|probe\|reserve\|release\|fence\|fence-edit\|unfence` |
| Receipts & logs | `GET /api/receipts`, `GET /api/receipts/{id}`, `GET /api/runs/{id}/log` (`offset`/`next_offset`/`reset`, `format=progress`), `GET /api/events/recent` (`entity_type`/`entity_id`/`event_type`/`search`), `POST /api/events/prune`, `POST /api/logs/channels`, `GET /api/logs/health` | `autofactory receipts list\|show\|logs`, `runs log`, `events recent\|prune`, `logs tail` |
| Daemon log | `GET /api/logs`, `GET /api/logs/stream` (SSE tail; `lines`, `once`) | `autofactory logs [--lines N] [--follow]` |
| Discovery & scheduler | `GET/POST/DELETE /api/discovery/sources`, `POST /api/discovery/run`, `POST /api/scheduler/{pause,resume}` | `autofactory discover` (streams progress live), `autofactory scheduler pause\|resume` |
| Queue viewer (optional) | `GET /api/items`, `GET /api/items/{id}`, `GET /api/runs/{id}/log` (`offset`/`next_offset`/`reset`, `format=progress`), `POST /api/scheduler/{pause,resume}`, `GET/PUT /api/scheduler/limits` (report carries `pool_ceiling` and the read-only `discovery` stages) | `autofactory tui` (`tui` extra): grouped queue table, item detail, live log tail, pause/resume and live caps |
| PRs & export | `GET /api/prs`, `GET /api/export?format=json\|md` | `autofactory pr status`, `autofactory export --format json\|md` |

The Pipeline Board no longer exists: the Work DAG and the Discovery page are the surface. `GET /api/graph`
returns one connected graph laid out left to right: the page runs the vendored Dagr `layout()` and
falls back to the classic `graph.js` SVG; the three source nodes feed the cards they originated,
`blocker` edges run between dependent cards, and leaf cards flow into the single **Shipped** drain
node. A rank taller than five cards wraps into top-aligned bands laid out left to right, so a flat
rank fills the canvas instead of stretching it into one tall column; edges are cubic curves anchored
on the packed cards. The graph box wheel-zooms (0.35x–2.5x) and drag-pans, opens at 100%, and offers
**Fit** (both axes, never upscaling) and **100%** controls with a zoom readout; below 0.6x it hides
card detail and action buttons so the overview is a readable map. Every card carries its dependency
readiness (`blocked`/`ready`/`shippable`), origin, and critical path; there are no state lanes, flow
groups, or separate unblocked section, and terminal (`done`/`retired`) items are excluded. A DAG
card's controls are Inspect, Promote (production `discovery` only), Advance (`support` only), Retry,
Park, and Cancel.

Reaching `done` stamps `shipped_at` and moves the card to the **Shipped** page; reaching `retired`
removes it from the board without appearing on Shipped, and a done item that leaves `done` clears
`shipped_at`. The Shipped page is a descending, time-ordered board backed by `GET /api/shipped`, which
returns done items shipped within the last 7 days newest first; older cards drop off the view while
their rows stay in SQLite as history.

Every board page carries the build that served it (`<meta name="board-build">`, echoed as the
`X-Board-Build` response header) and its action fetches send it back; a mismatch renders the topbar
"page build X, server build Y — reload" badge. A request under `/board/` or `/api/` that matches no
route answers JSON (`{"error": "route_not_found", "detail": …, "deployed_head": …, "hint": …}`) with
the build that served it, so a stale tab names the request path and the build difference instead of a
bare 404 page; every other path keeps Django's own 404/500 pages.

## Testing and Negative-Control Mandate

Every module under `autofactory/autofactory/` is validated with stdlib `unittest` under both `uv run --project autofactory --frozen python -B -m unittest discover -s autofactory/tests -t autofactory` and bare `python3`. Following repository convention, every safety, concurrency, and measurement invariant carries an explicit negative-control test proving the failure mode it prevents fails loudly.
