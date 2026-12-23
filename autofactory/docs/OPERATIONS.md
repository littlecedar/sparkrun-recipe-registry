# Autofactory Operations Guide

## 1. Workstation Prerequisites (`slopfarm`)

- Python 3.12+ (stdlib-only; zero third-party runtime packages and zero npm/Node toolchain).
- `omp` (`v19.4.1+`) on `PATH`. Stage turns run with `--no-tools --tools <built-ins>` so only
  the stage's allowlisted built-ins are reachable; MCP, extension, and custom tools are not.
- `gh` CLI authenticated for opening PRs against `littlecedar/sparkrun-recipe-registry`.
- **`sparkrun` `develop-next` alpha parity**: Verify both the workstation and head `.30` run the same `sparkrun` alpha build so local `sparkrun recipe validate --json` and `sparkrun run -n` match cluster runtime semantics:
  ```bash
  sparkrun --version
  ssh <user>@<head-ip> 'sparkrun --version'
  ```

## 2. Untracked Operator Configuration (`~/.config/autofactory/`)

Never commit cluster IPs, hostnames, or tokens to git. Create `~/.config/autofactory/config.toml` and `~/.config/autofactory/fleet.toml` with `chmod 600`:

### `~/.config/autofactory/config.toml`
```toml
[server]
host = "127.0.0.1"
port = 8420
# Accepted but ignored: the background supervisor publishes a health snapshot
# each tick; /api/status and /api/health always serve it (?fresh=1 forces a sweep).
health_cache_s = 5

[paths]
repo_dir = "/absolute/path/to/sparkrun-recipe-registry"
state_dir = "~/.local/share/autofactory"

[omp]
binary = "omp"
default_model = "@task"

[sparkrun]
binary = "sparkrun"

[github]
remote = "origin"
base_branch = "main"
branch_prefix = "autofactory"
gh_binary = "gh"

[gates.auto_approve]
# Initial per-type owner-gate policy. `true` = routine gates of that type resolve
# as actor "policy"; `false` = they wait for you. Missing entry = true. The live
# switch is <state_dir>/gate-autonomy.json (see "Owner-gate autonomy" below).
post_fit = true
license_unlock = true
asset_acquisition = true
ship_or_retire = true
failure_triage = true

[budget]
# Fallback item allowance every new card carries when spend-budget.json has no
# item_default_budget field. The Budget page sets the live default.
item_allowed_h = 12.0
item_allowed_usd = 3.0
[gc]
# Board dismissal and receipt retention (see "Garbage collection" below).
# interval_s and enabled seed the gc-sweep row once; edit the row afterwards.
enabled = true
interval_s = 3600
pr_card_grace_s = 3600
receipt_grace_s = 86400
shipped_card_grace_s = 10800
dry_run = false
```

### `~/.config/autofactory/fleet.toml`
(Replace the example username and `.invalid` hosts with the real SSH user and management addresses. Configure all six fleet nodes; the loader requires exactly one head and validates every declared node.)
```toml
[cluster]
name = "WOPR"
ssh_user = "operator"
head_node_id = "node-30"
remote_stage_dir = "~/.local/share/autofactory-stage"
beegfs_mount = "/mnt/beegfs"
beegfs_hf_hub = "/mnt/beegfs/huggingface/hub"
ssh_connect_timeout_s = 10
ssh_server_alive_interval_s = 15
ssh_server_alive_count_max = 3

[[nodes]]
node_id = "node-30"
role = "head"
host = "head-node.example.invalid"
memory_gib = 128.0
memory_risky_exclude = true

[[nodes]]
node_id = "node-31"
role = "worker"
host = "worker-31.example.invalid"
memory_gib = 128.0

[[nodes]]
node_id = "node-32"
role = "worker"
host = "worker-32.example.invalid"
memory_gib = 128.0

[[nodes]]
node_id = "node-33"
role = "worker"
host = "worker-33.example.invalid"
memory_gib = 128.0

[[nodes]]
node_id = "node-34"
role = "worker"
host = "worker-34.example.invalid"
memory_gib = 128.0

[[nodes]]
node_id = "node-35"
role = "worker"
host = "worker-35.example.invalid"
memory_gib = 128.0
```

The keys and names above match the strict schema accepted by `autofactory/autofactory/config.py`; do not add a separate `[ssh]` table or use the legacy aliases `beegfs_hf_cache`, `omp_bin`, `sparkrun_bin`, or `gh_bin`. Each node may set `ssh_port` (default `22`), and an SSH key may be set with `cluster.ssh_identity_file`.

## 3. Head `.30` & WOPR Cluster Setup (No Head Repo Checkout)

`autofactory` **never reads `~/src/sparkrun-recipe-registry` on head `.30`**. Every run streams a self-contained bundle (recipe YAML, adjacent lane-local `mods/`, local overrides for unmerged shared mods, and the target `benchmarking/<profile>.yaml`) into `~/.local/share/autofactory-stage/<run-id>/` and deletes it in `try/finally`.

Head `.30` and workers `.31`–`.35` only require:
1. Batch SSH access from the workstation (`BatchMode=yes`).
2. `sparkrun daemon status` reporting `"running": true` on all ranks.
3. `~/.config/sparkrun/clusters/WOPR.yaml` configured with `--transfer-mode local` and BeeGFS shared cache (`distribution.model.skip_fan_out: true`).
4. BeeGFS mounted at `/mnt/beegfs` on all ranks.
5. Out-of-tree plugins (`plugins/`) managed via `sparkrun plugins list|update` or an explicit SSH install when `plugins/` changes.

`"running": true` must survive reboots, so the daemon is a systemd **user** unit on every rank: `sparkrun-daemon-<binding>.service`, where `<binding>` hashes `~/.config/sparkrun/config.yaml` (`38a9d599553edfb16fba` on WOPR). Install it with `sparkrun daemon systemd install --now` (it writes `~/.config/systemd/user/sparkrun-daemon-<binding>.service` and enables it), or copy the tracked `autofactory/systemd/sparkrun-daemon.service` to that path; the tracked copy adds `RestartSec=3`. Then `loginctl enable-linger red` (without it the user manager — and the unit — only runs while `red` is logged in) and `systemctl --user daemon-reload && systemctl --user enable --now sparkrun-daemon-<binding>.service`. Verify per rank: `systemctl --user is-enabled` → `enabled`, `is-active` → `active`, `sparkrun daemon status` → `"running": true`, and `ps -o ppid= -C python` gives the pid of `systemd --user` (2104/1786/1773/1770 by rank), not a shell.

## 4. Installing & Supervising `autofactoryd`

The daemon runs on the Django transport (`webdjango` on uvicorn), so install the project venv with
the `web` extra first; no `collectstatic` step exists (WhiteNoise serves from finders).

```bash
uv sync --project autofactory --extra web
mkdir -p ~/.config/systemd/user
cp autofactory/systemd/autofactory.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now autofactory.service
systemctl --user status autofactory.service
```

The unit sets `AUTOFACTORY_PYTHON=~/src/sparkrun-recipe-registry/autofactory/.venv/bin/python`,
runs `autofactory-admin migrate --database=default` as `ExecStartPre` (the admin DB only; `factory.db`
needs no migration), then `bin/autofactory serve`. `serve` binds `[server].host:port` (default
`127.0.0.1:8420`), lands `/` on the work board (`/board/`; the Django admin stays at `/admin/`), and starts the
scheduler/prober loops exactly once from the ASGI lifespan; uvicorn's graceful shutdown is 5 s.

### Rollback to the stdlib transport (F0)

The last stdlib-transport commit is tagged `autofactory-stdlib-f0`. Roll back with one command pair;
`factory.db` and `admin.db` need no migration back.

```bash
git switch --detach autofactory-stdlib-f0
systemctl --user restart autofactory.service
```

The daemon starts with scheduling paused, with every production stage handler and the Discovery trigger registered (`status --json` reports `pipeline_ready: true`, `discovery_ready: true`, and `missing_support_handlers: []` when support dispatch is on). On startup it restores the scheduler's last intentional state: if that state was running and recovery opened no `unknown_exception`/`failure_triage` gate, it auto-resumes (`scheduler startup: auto-resumed; last intentional state was running`); it stays paused on a first run, when the last state was paused, when recovery opened such a gate, or when the pipeline is not ready. On startup it reclaims items a previous instance left `running` or `troubleshooting`: stale stage runs become `interrupted`, production items requeue with a restart budget (a repeated restart opens `unknown_exception`), and support items requeue with a `support.reclaimed` event and no gate. It reconciles provably dead sparkrun claims, reaps only verified-clean expired leases, sweeps orphaned head stage directories, and probes the fleet. If the startup log says `staying paused`, run `./autofactory/bin/autofactory scheduler resume`; stage turns then run on a worker pool capped by `scheduler.max_parallel_runs` (support is additionally capped by `support_max_runs`, default 1), and a stage that returns without advancing its item begins bounded troubleshooting and escalates to `failure_triage` only on an agent/bounds/triage-error verdict, instead of leaving it `running`.

`./autofactory/bin/autofactory discover` streams a sweep as it runs. Novel candidates land in the
`discovery` holding stage and appear on the Discovery page; accept one there (or run
`queue promote <id>`) to move it to `fit_assessment`, or reject it to retire it. Each work card and
item detail page also has an **Axe** form (reason required) that retires the card without deleting
receipts or history, including cards in troubleshooting. On a discovery-sourced holding card it
records the candidate in `discovery_refusals` under its candidate identity (model repo, else first
source URL) as `operator_declined` so later sweeps refuse it; other holding cards retire normally.
Axe stops any recorded sparkrun boot tied to the card and releases its lease only when the stop
verifies clean; otherwise the lease stays for orphan-lease repair and the reply warns. A manual
item-linked lease with no recorded boot stays held and the reply names the Fleet release action.
The Fleet page offers the same Axe on active non-fence leases (`POST /api/leases/<id>/kill`);
fences still require Unfence. Discovery candidates are never approval
gates and do not appear in the Approval Inbox; on the Work DAG they appear as cards under the
Discovery source node.

Approved work that reaches `done` moves to the **Shipped** page, a descending board fed by
`GET /api/shipped` that lists items shipped in the last 7 days. Older cards drop off the page while their
rows stay in SQLite as history; a `retired` item leaves the board without appearing on Shipped.

### Owner-gate autonomy

Routine owner gates do not wait for you. At startup and before every scheduler tick a `policy` pass
resolves each pending owner gate whose type is switched on, using the same DB transitions a manual
decision uses, and records `gate.resolved` plus `gate.auto_resolved` events with actor `policy`:

| Gate type | Automatic decision |
|---|---|
| `post_fit` | approve (fit_assessment → pre_production) |
| `license_unlock` | approve (the item resumes at its stage) |
| `asset_acquisition` (owner-stamped spend) | approve (the item resumes at its stage) |
| `failure_triage` (owner boundary) | approve only when `details.on_approval` names the requested action |
| `ship_or_retire` | approve only the gate's own `details.recommendation` when it is `ship` or `retire` |

`unknown_exception`, technical/delegated gates, discovery candidates, and a `ship_or_retire` whose
recommendation is `retest` (or absent) are never auto-resolved; the latter two warn once with a
`gate.auto_resolve_skipped` event and stay pending. Accept/reject on the Discovery page remains the
operator's routine decision.

A re-pin card is proposed only from a recorded `spec.repin.trigger`: `security` (a CVE/GHSA
advisory the new pin patches), `improvement` (a +5 % paired serve win, or a paired quality win above
its stated noise floor), `repair` (the old pin no longer resolves; parity only), or `operator` (the
same improvement/security thresholds). Drift alone is report-only and retires with `no_trigger`; a
neutral measurement retires with its number. A verified CVSS>7 security boot waits on the
`security` class (off by default and never auto-approved): the card names the CVE, score and recipe,
and approving it records `spec.repin.security_authorization` before any node is used.
`autofactory repin reconcile` applies the policy to every queued/awaiting re-pin card; it is a
dry-run unless `--apply` is passed, records every disposition (`item.repin_not_required`,
`spec.repin.outcome`), and is idempotent.

The live switch is one boolean per gate type in `<state_dir>/gate-autonomy.json` (atomic writes,
re-read every tick, no restart needed; a missing entry means the `[gates.auto_approve]` config
default, which is `true`):

```bash
curl -s http://127.0.0.1:8420/api/gates/autonomy                 # {"auto_approve": {...}, "file": "...", "file_error": null, "defaults": {...}, "file_overrides": {...}}
curl -s -X POST http://127.0.0.1:8420/api/gates/autonomy \
  -H 'Content-Type: application/json' \
  -d '{"gate_type": "ship_or_retire", "auto_approve": false, "actor": "operator"}'
```

A switched-off type leaves its pending gates pending; switching it back on resolves them at the next
tick. A malformed switch file keeps the last good policy, surfaces `file_error` in the GET, and
refuses a POST until fixed. To revert to full manual approval, set all five types to `false` (or add
`[gates.auto_approve]` entries with `false` and delete the file). Every switch flip is audited as
`gate.autonomy_updated` with the actor.

Gate types and decision classes are two axes (a gate resolves only when both are on). All three
operator surfaces render the same rows from `autonomy.overview` — key, label, effective on/off,
whether the row is executable, what it enables, and the live holdings (count plus up to three card
titles). Keys are composite because `post_fit` is both a gate type and a class:

```bash
./bin/autofactory autonomy                  # gate types, the merge switch and every class with holdings
./bin/autofactory --json autonomy           # the same rows as the `overview` JSON
./bin/autofactory autonomy set class:licence on
./bin/autofactory autonomy set class:ambiguity on   # refused: not executable
curl -s http://127.0.0.1:8420/api/gates/autonomy    # the report carries the same `overview` rows
```

The TUI shows the identical table on its Autonomy screen (`a`), including the Held column; the web
panel keeps its forms and groups the class rows by risk. `autonomy set` posts through the same API
route and store setter as the web switch, so a flip is audited and visible on the next tick
everywhere.

### Item budget and its overage

Every card carries its own allowance in `spec.budget`: `allowed_h` and `allowed_usd`. Creation
resolves it as the explicit spec pair, else the Budget page's `item_default_budget` in
`spend-budget.json`, else `[budget] item_allowed_h`/`item_allowed_usd` in `config.toml` (default
12 h / $3). The Budget page shows both fields (`item_allowed_h`, `item_allowed_usd`); empty fields
remove the document field and restore the config fallback. Edit one card with
`POST /api/items/<id>/budget` `{"allowed_h": 8, "allowed_usd": 5, "actor": "operator", "note":
"…"}` — the pair is validated (> 0 h, >= $0, finite) and audited as `item.budget_set` with a
before/after and the note. An explicit pair IS the ceiling, even below the derived track base
($5.25 production, $3.75 support); the derived base applies only to a card with no explicit pair.

On every stage transition the runtime compares the card's measured cost (`stage_runs.cost_usd`) and
real elapsed time (`estimates.run_seconds`; interrupted runs excluded, never capped per stage)
against that allowance plus granted extensions. Only a genuine overage opens a gate: one owner
`failure_triage` gate per overage window (`origin=item_budget`), naming measured vs allowed money
and time, the overage, the waiting turn, and the bounded extension approving grants — the waiting
stage's declared budget, stated in dollars and hours and what it buys. Within budget nothing is
raised; downloads, builds and retries are governed by their own gate classes. While the gate is
pending the item is awaiting approval, so it cannot be asked twice; after an answer the same
overage is not re-raised until a later turn spends or runs past the answered measurement. Approving
adds the extension to the explicit ceiling (audited as `item.budget_extended`) and requeues the
item; rejecting (`item.budget_declined`) retires it when the budget gate is its last blocker,
otherwise it stays parked on the other blockers. The autonomy resolver never approves an
`item_budget` gate.

Existing cards are migrated once with `./autofactory/bin/autofactory budget backfill` (read-only
report) then `--apply`; it writes the configured default pair, records the prior pair and any
extensions it replaced in `spec.budget.history`, appends `item.budget_set`, and is idempotent.

The same file carries a top-level `"pr_merge"` boolean (default `true`, `GET` reports it as
`pr_merge`). With it on, the scheduler pass reconciles every open `autofactory/` PR through the
same `request_pr_merge` path as the board's Merge button: it links each PR to its owning item by
recorded URL, support artifact, branch or body marker and fails closed on an unknown/ambiguous
owner. Readiness comes from content state — the owner is done, retired by an inclusion retirement,
or the live head is the commit it authored and validated while it is not actively authoring and no
newer attempt of the same work exists. Clean PRs take the free lane slots first; dirty PRs are
queued for the merge worker's rebase and dirty blocked jobs get their rebase repair card. Draft,
operator-branch, actively-authored, still-repairing and already-queued/blocked PRs are skipped
with one deduplicated `pr.auto_merge_skipped` event; each queue records
`pr.auto_merge_queued`. Jobs and repair cards whose PR is no longer open are reconciled (merged →
job done, closed → retired); a queued repair card for a closed/merged PR is retired
(`item.repair_superseded`) and is never dispatched. An open PR whose head already landed elsewhere
is closed with evidence (`pr.superseded_closed`), never while a merge job or active owner holds it.
A blocked job is retried through the board's Retry path only when its owner is still eligible, its
repair card finished after the block, the PR is open and mergeable, the head moved past the repair
card's record with all checks green, and fewer than two auto-retries were spent
(`pr.auto_merge_retried`); a red/conflict block with no repair card creates one and stays blocked.
`autofactory pr reconcile` is the read-only classification; `--apply` executes it. Flip the switch
with `{"gate_type": "pr_merge", "auto_approve": false}`.

### Spend budget

Measured spend is recorded whether or not a budget exists: every finished stage turn stores omp's
own reported cost and (since schema v13) its model/provider, and a budget adds the limit on top.
The settings file is `<state_dir>/spend-budget.json`; a missing file, or `"total_usd": null`,
means no budget and no behavior change.

```json
{
  "version": 1,
  "revision": 3,
  "updated_at": "2026-12-08T20:00:00.000000Z",
  "updated_by": "operator",
  "window": "weekly",
  "total_usd": 50.0,
  "thresholds": {"warn_pct": 80.0, "pause_pct": 100.0, "stop_pct": 120.0},
  "pause_classes": ["spend", "model_download", "container_build", "external_access", "credentials"],
  "limits": {"track:production": 40.0, "class:model_download": 10.0},
  "node_hour_usd": 0.0,
  "item_default_budget": {"allowed_h": 12.0, "allowed_usd": 3.0}
}
```

`item_default_budget` is the item allowance every new card carries; `null` or an absent field
falls back to `[budget] item_allowed_h`/`item_allowed_usd`.

Windows are half-open UTC calendar windows (daily 00:00, weekly Monday 00:00, monthly 1st 00:00).
Measured spend is stage-run `cost_usd` started inside the window plus node-hours for item-attributed
leases when `node_hour_usd` is above zero. Approved owner gates' declared `cost_usd` is shown beside
it as committed spend and is never added. Discovery turns have no stage-run row, so discovery spend
is not counted by the budget.

```bash
curl -s http://127.0.0.1:8420/api/spend | jq '{status, spent_usd, total_usd, pct, projected_usd}'
curl -s -X POST http://127.0.0.1:8420/api/spend/budget \
  -H 'Content-Type: application/json' \
  -d '{"window": "weekly", "total_usd": 50.0,
       "thresholds": {"warn_pct": 80, "pause_pct": 100, "stop_pct": 120},
       "limits": {"track:production": 40.0}, "actor": "operator"}'
./autofactory/bin/autofactory spend show          # same report
```

Tiers are inclusive (`>=`): `warn` shows the band and records one `spend.budget_tier` per window;
`pause` keeps the classes listed in `pause_classes` from auto-approving (their gates stay pending
with one stable `gate.auto_resolve_skipped` reason; other classes still resolve); `stop` refuses new
dispatch as `at_spend_budget`, while merge jobs, merge-repair cards and running work continue.
The report also carries `remaining_usd` (`total_usd` minus measured spend, floored at zero; `null`
when no total is set). Re-pin promotion is driven by it: a Discovery card is promoted while
`remaining_usd` covers its expected cost, and refused with `budget_exhausted` when it does not, or
when `remaining_usd` is unknown (`total_usd` null) — so leaving `total_usd` unset stops promotion
entirely, while dispatch itself stays unlimited until the `stop` tier.
Scheduled discovery refuses once per window (`discovery.scheduled_skipped`); an operator-triggered
discovery still runs. Health names the stop in its banner and reports queued work as
`spend_budget_reached`, never starved. Empty a threshold to disable that tier.

Scope limits (`limits`) are ceilings that only suppress: `track:<production|support>` stops that
track's new dispatch (`at_spend_limit:<track>`); `class:<decision class>` keeps that class's gates
pending when their declared cost would cross the limit; `model:<id>` and `provider:<name>` are
shown as over-limit warnings only (the model is chosen per stage turn, not per item).

Recovery: a malformed file or an unknown `version` keeps the last good document in force, reports
`file_error` in the API and on the band, and refuses writes. Fix the file or delete it, then save
again from the Budget page (`/board/budget/`) or the API — the file is reconstructible from the
newest `spend.budget_updated` event, which records before/after. Raising the budget (or a window
rollover) resumes approvals and dispatch with no restart and no latch. To fill model/provider on
older stage runs, run `./autofactory/bin/autofactory spend backfill --since 2026-12-01T00:00:00Z`;
it is idempotent, never automatic, and appends `spend.backfill`.

Fenced nodes stay healthy in the fleet view; a fence only removes them from automated placement. Every rank, fenced or not, must run its sparkrun daemon (`sparkrun daemon start` on the node, verified with `sparkrun daemon status`).

Approved asset acquisitions download checkpoints with `hf download` on head `.30` into `cluster.beegfs_hf_hub`, and execute container builds: one free node is leased, the item branch is built for `linux/arm64`, the image is pushed to `ghcr.io` and made public, the anonymous pull probe must pass, and the captured digest is pinned on the branch with a receipt carrying the build log. Publishing a *new* package's visibility needs a token with `write:packages`; when the change is refused and the image is not anonymously pullable, the failure names the missing scope instead of a bare 404.

A checkpoint download is one resumable head-side command, shaped exactly like the daemon's own
(`runtime.py`'s approved-acquisition hook):

```bash
HF_HUB_CACHE=<cluster.beegfs_hf_hub> hf download <org>/<name> --revision <40-char sha>
```

Pass the full pinned revision and neither `--include` nor `--exclude` (include patterns are silently
dropped, and the asset gate wants the whole snapshot); a partial transfer is safe to rerun without
deleting blobs first. Completion is the snapshot directory the asset check reads
(`fleet.snapshot_dir_for_model`): `<cluster.beegfs_hf_hub>/models--<org>--<name>/snapshots/<sha>`
holds every file of that revision, non-empty, no entry still an unfetched git-lfs pointer, and each
entry resolves into the sibling `blobs/` tree. Because the sentinel is that BeeGFS path, a download
run anywhere else — a node's `~/.cache/huggingface`, or a host without the pool mounted — succeeds
without moving the gate.

Open the board at `http://127.0.0.1:8420/board/` (`/admin/` is the Django admin) or use the
full-parity CLI from any directory:
```bash
./autofactory/bin/autofactory status
./autofactory/bin/autofactory gates list --status pending
./autofactory/bin/autofactory fleet status
```

### Daemon log

`autofactoryd` writes an INFO log to `<state_dir>/logs/autofactoryd.log`
(`~/.local/share/autofactory/logs/autofactoryd.log` by default; rotated at 5 MiB, three backups)
and mirrors every record to stderr, so `journalctl --user -u autofactory.service` still shows it.
Unhandled stage exceptions, stage failures, startup recovery, reconcile/probe errors, and uncaught
API errors are logged with their traceback; they are no longer visible only inside a gate's `details`.

Tail it from either surface:
```bash
./autofactory/bin/autofactory logs --lines 200      # one-shot
./autofactory/bin/autofactory logs --follow         # live SSE stream
```

The Web UI Activity page streams factory events; per-run logs live in the item drawer. The daemon log
itself is available over `GET /api/logs/stream` (SSE) and `GET /api/logs?lines=200` (JSON), and from the
CLI via `autofactory logs --follow`. The gate cards' `details` disclosure still carries the stored traceback
for an `unknown_exception` gate.

## 5. Django Admin Sidecar (Optional)

The Django daemon already mounts `/admin/` on `:8420`. The sidecar remains for browsing the same
data on a second port (`127.0.0.1:8421`) while the daemon is stopped. It keeps its own SQLite
database (`<state_dir>/admin.db`) and opens `factory.db` query-only; the only mutation path is the
Gate approve/reject/defer actions, which call `FactoryAPI.handle()` so CAS and the append-only
`events` row are preserved.

```bash
cd autofactory
uv sync --project . --extra web
bin/autofactory-admin migrate --database=default     # only ever migrate the admin DB
DJANGO_SUPERUSER_PASSWORD=... bin/autofactory-admin createsuperuser
bin/autofactory-admin                                 # uvicorn on 127.0.0.1:8421
```

- Use `http://127.0.0.1:8421/admin/`, never `localhost` unless
  `AUTOFACTORY_ALLOWED_HOSTS` includes it (the shim default is `127.0.0.1`; `serve` derives its own
  list from the bind host).
- Secrets/paths: `<state_dir>/admin.db` and `<state_dir>/admin.secret` (mode `0600`); the shim
  sets `umask 077`. `bin/autofactory-admin` is the only supported entrypoint (no `manage.py`).
- `systemd/autofactory-admin.service` mirrors the daemon unit; install it like section 4.
- Destructive checks run on a **copy** of `factory.db` (`sqlite3 factory.db ".backup /tmp/x.db"`
  then `AUTOFACTORY_FACTORY_DB=/tmp/x.db`), never the live file. Without the env override the
  sidecar fails closed when `factory.db` is missing rather than creating an empty one.

## 5b. Logging Daemon (channels + WebSocket tails)

The logging daemon is a separate loopback process; it owns every long-lived SSH log tail.

```bash
cp autofactory/systemd/autofactory-logs.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now autofactory-logs.service
curl -s http://127.0.0.1:8422/healthz         # {"ok": true, "channels": N, ...}
journalctl --user -u autofactory-logs -n 100  # daemon log
```

- Config `[logs]` in `config.toml`: loopback `host`, `port` (default 8422), backlog, key/idle TTLs,
  `persist_bytes` (default 16 MiB), `reconnect_max_s`. Binding any non-loopback host fails closed.
- The daemon shells out to the installed `sparkrun logs <job> -f -a --tail N`; it never patches or
  requires a sparkrun build. A missing flag logs `sparkrun_flag_unsupported` and degrades instead of
  failing. Boot channels tail `launch.log`/`sparkrun_serve.log` until the job id is known.
- `autofactory logs tail <job-id>` and `autofactory logs tail --run-id <run-id>` open a channel and print
  the WebSocket stream; `autofactory runs log <run-id> --follow` follows a stage transcript or the
  persisted arm log. If a run's channel cannot be created (daemon down, bad request), the executor
  warns once, retries at most three times with backoff, records a `stage_run.log_channel_missing`
  event on the run, and lets the boot proceed without live logs.
- Retention: `autofactory events prune --progress-days 7 --dry-run`, then `--yes`. Only `%.progress`
  volume rows are pruned by default; gate/item/receipt/stage-run-finished evidence is protected. The
  command appends an `event.pruned` audit row; `VACUUM` remains manual.

## 5c. Queue Viewer (Optional TUI)

An optional full-screen console viewer reads the same loopback API as the board and the CLI; the
only writes it can make are the documented scheduler controls (pause/resume and live caps).

```bash
cd autofactory
uv sync --extra web --extra tui
uv run --extra web --extra tui bin/autofactory tui
# or from the repo root:
uv sync --project autofactory --extra web --extra tui
uv run --project autofactory --extra web --extra tui autofactory/bin/autofactory tui
```

`bin/autofactory-tui` is the short form: it picks an interpreter that already imports
`textual` (else falls back to the `uv run` line above) and execs `autofactory tui` in the
foreground.

Both extras are synced because the viewer and the daemon share this project venv; a `--extra
tui`-only sync would prune Django and uvicorn and break the board on the next daemon restart.
It needs an interactive terminal (stdin and stdout must be a tty) and talks to
`--url`/`AUTOFACTORY_URL` (default `http://127.0.0.1:8420`). The queue table groups items as
Needs you, Running, Queued, Held, and Discovery hold, with state, stage, title and age (nodes and
retries appear from 100 columns); terminal items are excluded and the order is labelled priority,
not exact dispatch order. Details and logs are read-only; a bare `q` quits, `escape` goes back.

| Key | Action |
|---|---|
| `q` | quit |
| arrows, `j`/`k`, pgup/pgdn | move or scroll |
| `enter` | open the item detail |
| `l` | tail the item's latest stage run (1 s follow while open; `f` toggles follow; a booted run opens on its live boot log) |
| `t` | cycle the run's log sources: stage transcript, boot log per leg, serve log per rank, launch, watchdog (absent ones are labelled) |
| `r` | refresh every panel now |
| `p` | pause or resume (asks first, after a fresh status read) |
| `c` | show and edit the live caps |
| `m` | show and set the per-worker model slots (one save writes the whole file) |
| `+`/`-`, `enter`, `x`, `s` | adjust a cap, type an exact value, clear it, save (asks first, showing the diff) |

Live scheduler caps: `[scheduler] pool_capacity` in `config.toml` (default 64) sizes the worker
pool and is the ceiling for every cap; a config with `pool_capacity` below `max_parallel_runs` is
refused. Caps may be raised live up to the ceiling and take effect at the next scheduler tick;
raising the ceiling itself is a config edit plus a daemon restart. A cap of `0` stops new starts in
that lane and never means unlimited; a zero stage cap is absolute for ordinary stage dispatch,
`queued_no_run` forced turns and merge-repair cards at that stage, while the mechanical merge-job
and asset lanes keep their respective cap exemptions. Merge jobs are exempt, and both merge lanes
are unlimited by default: merge repairs use the optional top-level `merge_repair` lever (absent or
null = unlimited; a positive integer caps, 0 stops; exempt from the track and nonzero/null stage
caps but still bounded by `max_parallel_runs`) and merge jobs the optional `merge_lane_cap` lever
(`[scheduler]` or the same file; absent or null = unlimited, a positive integer caps, 0 is refused)
while merge dispatch is single-flight (queued merge jobs wait with `merge_in_flight`), and a
support track cap of `0` stops that queue. An older daemon rejects the whole limits file once it
contains `merge_repair` or `merge_lane_cap: null`, so delete those keys before rolling back. A
rejected save shows the API's own sentence (for example
`stages.authoring must be <= 64`) and leaves the editor open.

## 6. Day-2 Troubleshooting

- **Stale `sparkrun` execution claims (`operations.sqlite3`)**: `executor.py` automatically reconciles provably dead-owner claims (`alive == false` with complete `(pid, boot, created)`) and defers cleanly on live foreign claims.
- **Dirty teardown / survivor container**: `perf.py` keeps the SQLite lease held and opens a `failure_triage` gate so no second job can boot onto an unverified node until resolved.
- **On-demand snapshots without git noise**: Run `./autofactory/bin/autofactory export --format md` (or `json`); never commit runtime state or board ticks to `main`.
- **A gate reads `unknown_exception`**: open the gate card's `details` or run `./autofactory/bin/autofactory logs --lines 200`; unhandled stage exceptions are now logged with their traceback to `~/.local/share/autofactory/logs/autofactoryd.log`. A restart-recovery gate (`details.reason == "daemon restart"`) means the daemon stopped while that item ran, not that the stage crashed.

## 6b. Scheduled tasks and the deploy-pending fence

The daemon owns its periodic work: `scheduled_tasks` rows with in-code handlers, seeded at upgrade.
There are no systemd timers for them and no shell command strings. The first one is `deploy-check`
(hourly, 120 s timeout, due at every daemon start). It compares the running code identity with
`origin/main` and the serving worktree; when the checkout is dirty, or the running head is not the
branch tip, it writes `<state_dir>/deploy-pending.json` and the scheduler refuses stage, support and
merge dispatch with the stable reason `deploy_pending` (the scheduler is not paused; in-flight runs
finish). Health and `/api/status` carry `deploy` (the marker) and `update_pending` (the revision
comparison); the Scheduled page shows both short heads, the outcome word and Run now / Disable-Enable.

Restarting from a clean checkout at `origin/main` is the deploy that clears the fence. The deploy
command clears the marker after a verified restart; a daemon process that started after the raise is
the evidence that lets the next check clear it on its own. Disabling `deploy-check` stops new raises,
but an existing marker keeps refusing. The first deploy that lands this feature must be on
`origin/main`; otherwise the new daemon starts fenced (visible on the Scheduled page) until the
checkout is brought up to date.

`autofactory deploy check` remains a manual operator command over the recorded
`deploy-state.json` head (exit 0 up to date, 1 pending, 2 cannot prove).

A window that aborts (a fence breach, a drain that never reaches zero, a failed verify) leaves
its own pause in force, and `autofactory-deploy --apply` pauses as `autofactory-deploy` with a
reason starting `autofactory-deploy: drain before restart`. A later successful window recognizes
that pause as its own leftover, prints
`pause: leftover from an aborted deploy (actor=…, at=…, reason=…); will clear it on success`,
and resumes the scheduler after the verified restart — or, when the retry finds the new head
already deployed, on that up-to-date `--apply` (`resume: cleared the deploy's leftover pause`) —
so an aborted deploy never strands the factory paused. A pause set by any other actor — a person,
the TUI, the queue viewer — is never lifted: the deploy leaves it in force and says so.

The same machinery runs the Discovery track's **scout** stage (`discovery`, 1800 s timeout, due at
startup). It is the **single Discovery driver**: its handler calls the runtime's forced
`maybe_scheduled_discovery` and blocks, so the task claim prevents a second sweep and the outcome
carries the discovered count or the failure reason. A failure (including a budget-stop skip) is
recorded and retried on the capped backoff, never silently skipped. `[scheduler] discovery_interval_s`
is accepted but no longer consulted; the background maintenance hook no longer calls discovery, so
the config cannot start a second driver. Disabling the task stops the sweep; re-enable it here or run
one sweep from the Discovery page.

The other two stages, `intake_new` and `intake_repin`, are tick-driven and have **no scheduled row**.
Their live settings are one operator document, `<state_dir>/stage-policies.json`, read by the
scheduler on every tick:

```bash
autofactory track show                      # the three stages, cadence, last pass, depth, refusals
autofactory track set intake_new --enabled --per-tick 2 --per-day 8
autofactory track set intake_repin --no-enabled
autofactory scheduled set discovery --at-hour 02:00   # the scout's schedule
```

The Discovery page's **Discovery track** panel and the TUI's `d` screen edit the same document
through `GET`/`PUT /api/discovery/track`; the scout row is edited as the scheduled task, not through
that API. `intake_new` ships disabled (one pass per 5 minutes at most, 1 per pass, 8 per UTC day, 8
in flight, cards at least an hour old, kinds model/runtime/combo); `intake_repin` ships enabled with
`0 = unbounded` ceilings. A malformed policy file keeps the last good document in force and refuses
edits until repaired; the panel shows the parse error. Screening refusals are terminal: the card is
logged in `discovery_refusals` (the panel lists the count and the last keys), deleted, and the sweep
never offers the identical card again.

A host upgrading with a legacy `[scheduler.intake]` table gets it split by kind into the two policies
on the first start (`intake_new` for model/runtime/combo, `intake_repin` for repin; the table's
`enabled` applies only to the stages its kinds selected), audited `stage_policies.migrated`, and the
section is removed from `config.toml` with a `config.toml.bak-stage-policies` backup. The one-time
marker is `<state_dir>/stage-policies.migrated.json`; a table re-added after that is ignored and
logged. The key stops being accepted in the next release.

## 6c. Garbage collection (`gc-sweep`)

`gc-sweep` is a third seeded scheduled task (900 s timeout, due at every daemon start). It is not
gated on the dispatch pause: it deletes nothing live.

- **Cards leave the board by dismissal, not deletion.** A card is dismissed once it is terminal, has
  no unresolved gate and no unfinished stage run, and either its PR is `MERGED`/`CLOSED` (after
  `pr_card_grace_s`, default 1 h) or it is a PR-less shipped/support card (after
  `shipped_card_grace_s`, default 3 h). `autofactory gc status` shows the last report; undo with
  `POST /api/items/{id}/undismiss` (or `POST /api/items/{id}/dismiss` to hide one by hand). The card
  is absent from every board page and from `/api/items`, present at `/api/items?dismissed=1` and in
  the JSON export.
- **Receipts are deleted only after their digest merges.** The sweep appends one frozen line per
  eligible receipt to `attic/<lane>/RECEIPTS.md` and opens a PR on `autofactory/gc-receipts`
  (one open at a time). Nothing is deleted by that PR. **The digest-merge step is yours or the normal
  merge lane's**: land the PR. The next sweep sees `MERGED`, fetches `origin/<base>`, verifies every
  stored line and sha256 from `FETCH_HEAD`, and only then deletes the receipt rows (one transaction)
  and their directories under `<state_dir>/receipts/`.
- **Eligibility** needs all of: the owning item is `retired`; every stage run of that item finished;
  no tracked file outside `attic/*/RECEIPTS.md` cites the receipt's `rcpt-…`/`run-…` id; the receipt
  dir resolves inside the receipts root; `receipt_grace_s` (default 24 h) elapsed since the item's
  last update. A still-shipped arm (its recipe file is under `recipes/`) keeps its receipts forever.
- **A refusal is the safe outcome; a thrown leg is not.** Any failed fetch, missing line, hash
  mismatch or unreadable digest writes `gc.refused` naming the blocker and deletes nothing (the
  task stays `ok`). A leg that throws makes the task `failed` with the leg and its error named in
  `last_detail`, while the counts still report; the per-leg verdicts are in the report's `legs`
  block. The report lands in `<state_dir>/logs/gc/gc-latest.json`. `autofactory gc run --dry-run` computes every candidate and
  writes nothing (no event, branch, row or directory), which is the way to preview a sweep.
- **Terminal branches are reclaimed.** The sweep's `branches` leg deletes a remote branch only
  when its `pull_requests` record is `merged`/`closed` past `[gc].branch_grace_s` (default 24 h), or
  when it is a factory-prefix branch (`autofactory/`, `agent/`, `fix/`) with no record at all and a
  tip past the grace. Never `main`, never a branch with a live record, never one a non-terminal item
  claims, and never `autofactory/gc-receipts` while a digest is open. Each delete writes
  `pr.branch_pruned {branch, reason: pr_terminal|no_pr}`; a failed fetch lists nothing and deletes
  nothing. `autofactory gc run --dry-run` lists the candidates without deleting.
- **Blast radius.** Irreversible: the purged receipt row and its artifact tree, and a deleted
  branch (recoverable only from a clone still holding the ref). Surviving: the digest line,
  `receipt.recorded` and `gc.receipt_purged` events, the stage runs, the item row and the PR.
  Dismissal is fully reversible.

## 6d. Watch decisions

The `watch` scheduled task still runs report-only: it records and closes findings, repairs nothing,
and spends nothing. On an explicit acting pass, each repairable finding (a stalled item, a dead run,
an orphan lease, a broken cadence) gets one bounded `omp` turn that may pick the finding's one
allowed repair or decline. The call cannot invent a repair, dispatch work, resume the scheduler, or
change a budget or a gate. A decline, a refused answer, or a bound kill leaves the row open, and the
existing two-agent escalation applies.

- **Bounds live under `[watch.decisions]`** in `config.toml`: `timeout_s` (900), `budget_usd`
  (0.25 per decision), and `pass_budget_usd` (1.00 per pass). There is no count. A misspelled key,
  a non-positive bound, or a pass budget below one decision refuses service start, so a typo cannot
  remove a bound.
- **A pass stops on money, not on a row count.** Before each decision it reserves one worst-case
  decision; when the remainder cannot pay one more it stops, and the report carries
  `decisions_stopped: "pass_budget"`, the amount spent, and the rows left. A turn that exceeds its
  time or money ceiling repairs nothing, keeps the row open, and records `timeout` or
  `budget_exceeded` on the run and on the finding row.
- **Every call is in the money record.** It is a `stage_runs` row with `stage='watch'` and
  `run_kind='watch'` on the finding's work card, finished with the reported cost, model, provider,
  and the decision in `output`. A finding with no work card (a scheduled task's cadence, a lease
  whose item is missing) keeps the deterministic allowlist instead, so it costs nothing.
- **The command line decides too.** `autofactory watch run --apply` builds the same runner and live
  role store the daemon builds; `watch run` without `--apply` is the report-only pass.
- **Configuration notices are inert.** `role_default_fallback` (eight standing warnings on a fresh
  install, naming the generic default), `role_default_missing` (informational), and
  `stage_budgets_unconfigured` (informational) never repair, escalate, or call a model.
- **Before deploying:** back up `factory.db` (`.backup`). The run table is rebuilt once on the next
  start to accept the `watch` stage and run kind; rows are preserved, and no step budget value
  changes, so no config retune is needed.

## 6e. Returning and fast-forwarding the shared working clone (`repo_sync`)

`repo_sync` is a seeded scheduled task (600 s interval, 120 s timeout) that keeps one long-lived
working clone on its remote branch. It exists because agent sessions sometimes leave that clone
checked out on their own branch; returning it to the configured branch is the task's first job, and
fast-forwarding it is the second. It ships **disabled**; a host opts in in its untracked
`config.toml`:

```toml
[repo_sync]
enabled = true
path = "/home/op/src/sparkrun-recipe-registry"  # required once enabled
remote = "origin"
branch = "main"
```

`[repo_sync] enabled` is authoritative: it is re-applied to the task row at every daemon start, so
flipping the key takes effect (or stops the task) without editing the row by hand. There is no
hardcoded clone path in tracked code; `enabled = true` without a `path` is a config error.

Each pass first reads `git rev-parse --abbrev-ref HEAD` and returns the clone to the branch:

- **Clean on another branch** (including a detached HEAD): `git switch <branch>` and the detail
  starts `restored-from:<name>`. Untracked peer scratch never blocks a switch, because it does not
  block a plain `git switch` either.
- **Dirty on another branch**: nothing is touched — a session may be mid-work there — and the detail
  is `off-branch:<name> dirty:<n> paths (…)`.
- **A switch git itself refuses** (an untracked file in the way of the branch): nothing changes and
  the detail is `switch-refused:<first stderr line>`. No forced checkout, no stash.

Then it fetches `branch` from `remote` into `refs/autofactory/repo-sync/<branch>` — a private ref, so
a concurrent agent's fetch in the same clone cannot swap the tip between our fetch and our merge —
and fast-forwards with `git merge --ff-only` only when **all** of these hold:

- HEAD is on the configured `branch` (restored above, or already there),
- `git status --porcelain --untracked-files=no` is empty (untracked peer scratch is allowed),
- HEAD is an ancestor of the fetched tip.

The schedule itself is three layers: the `TASK_SPECS` seed, `config.toml`
`[scheduler.tasks.<name>]`, and `<config_dir>/schedules.toml` overriding both per key. Every named
task is re-applied on start, so a hand-edited row is replaced. A fixed-hour task runs once a day at
its local `at_hour` in `[scheduler] time_zone`; it never catches up at startup, and `Run now` is the
catch-up. Edit it from the Scheduled page or `autofactory scheduled set <name> --at-hour HH:MM`.

Anything else is refused with the reason in the task's `last_detail` (shown on the Scheduled page
and in `GET /api/scheduled-tasks`) and nothing is written:

| detail | meaning |
| --- | --- |
| `dirty:<n> paths (a, b, c …)` | `<n>` tracked paths modified; the first five are named |
| `off-branch:<name> dirty:<n> paths (…)` | on another branch with tracked dirt; left alone |
| `switch-refused:<stderr line>` | git refused the return to the branch; HEAD and worktree untouched |
| `diverged (… not behind …)` | HEAD is not strictly behind: a local commit or a rewritten remote |
| `fetch-failed:<rc> (<stderr line>)` | the fetch itself failed; the ref and worktree are untouched |
| `merge-failed:<rc> (<stderr line>)` | HEAD or the index moved between the checks and the merge |
| `status-failed:<rc>` / `head-failed: …` | git could not answer the precondition questions |
| `no-path: …` | no `[repo_sync] path` configured |

Any refusal that comes after a successful restore carries a `restored-from:<name>; ` prefix, so the
row still records the heal. A whole pass that finished something is outcome `ok` (including a
restore with nothing to fetch); an already-current clone is `in_sync`. There is no reset, stash,
clean or delete in this task, and a dirty clone is never fast-forwarded even when the incoming diff
looks harmless. Refusals record outcome `refused` and run again at the normal interval (no
backoff): they are the safe outcome, not a failure. The watch detectors read the same clone:
`shared_checkout_off_main` reports it left on another branch or carrying tracked modifications,
and `shared_clone_dirty` warns once that tracked dirt has sat for 10 min; being merely behind is
the state this task corrects rather than an alarm.

## 6e-bis. Keeping the registry clones current (`registry_sync`)

A `@<registry>/…` ref resolves from that registry's per-host clone
(`~/.cache/sparkrun/registries/<name>`), and the manifest pins no commit, so a clone is whatever
that host last fetched. `registry_sync` is a seeded scheduled task (600 s interval, 120 s timeout)
that fast-forwards each configured clone on **both** launch hosts — the head, which runs a fence's
`sparkrun run`, and the daemon host, whose in-process listings read it. It ships **on**; a host
changes the list in its untracked `config.toml`:

```toml
[registry_sync]
enabled = true
registries = ["littlecedar"]  # names only; the head's registries.yaml is remote
branch = "main"
interval_s = 600
```

`registries` is a non-empty list of registry names (`^[A-Za-z0-9][A-Za-z0-9_.-]*$`), deduped in
order. An empty list or an impossible name is a config error; an unknown name is not — existence is
proven per target at sync time, where sparkrun's own `registry update <name>` refuses it and the
target records `unknown-registry:<name>@<host>`. `enabled` is re-applied to the task row at every
daemon start. The daemon host's clone is synced only when it already exists, so no cache is
populated on a machine that never read one.

Each pass probes the clone (path, branch, HEAD, tracked dirt), creates an absent one through
`sparkrun registry update <name>`, and otherwise fetches `branch` into
`refs/autofactory/registry-sync/<branch>` and fast-forwards with `git merge --ff-only`. A shallow
clone cannot prove ancestry, so a refused merge is retried after `fetch --deepen=500` (up to eight
rounds) and then `fetch --unshallow`; only then is a refusal reported. There is no reset, checkout,
stash, clean or force anywhere in this task:

| detail | meaning |
| --- | --- |
| `dirty:<n> paths (…)` | tracked paths modified; HEAD and worktree untouched |
| `detached:<sha>` | HEAD is detached; nothing written |
| `diverged: head=<sha> tip=<sha> ahead=<n> behind=<n>` | a local commit or a rewritten remote |
| `fetch-failed` / `create-failed` / `merge-failed` / `switch-failed` | the call failed; nothing applied |
| `unknown-registry:<name>@<host>` | the target's own `registries.yaml` has no such name |

A whole pass is `ok`, `in_sync`, `refused` (a deliberate safe no-op) or `failed`; the worst target
wins and the detail lists every target. One `registry_sync.synced` event per pass carries the fact
per registry per host (`head`, `origin`, `behind_by`, `advanced`, `dirty`, `outcome`); `watch`
reports a clone that cannot serve as `registry_freshness` (critical: missing, unreadable, detached,
dirty, diverged or never synced; warn: a fence's recipe is absent or at a different revision). The
finding is inert — its repair is the task row, a re-pin, or Run now, not a resolver turn.

**The fence start is gated on content.** Before a `kind = "sparkrun"` fence start, the head — as
the start's own ssh user and environment, no `HOME` override — must show `$p/.git`, list exactly
one entry whose name is the fence's `@<registry>/<name>` ref with its path under `$p/`, and that
file's `sha256sum` must equal the fence's recorded `recipe_revision`. Refusals are distinct and
fail closed: `registry-clone-unreadable` (head unreachable, `sparkrun` not on the start's PATH, no
`.git`, unreadable path), `recipe-absent`, `recipe-ambiguous`, `recipe-revision-missing`,
`recipe-revision-mismatch` (both shas named). The proof never reads the daemon host's clone, and it
runs for the ref's registry whether or not that registry is listed in `[registry_sync]`. A commit
to a pinned recipe therefore blocks that fence's next start until the fence records the new sha.

## 6f. Self-deploy a paused or idle queue (`self-deploy`)

A paused queue, or an idle one with no live stage run, deploys itself when an update is pending: the
seeded `self-deploy` scheduled task (300 s interval, 3600 s timeout) runs the deployed checkout's
`autofactory-deploy --apply` — the same audited command an operator runs — so no person or agent is
needed to restart the factory after an aborted window leaves it paused, or when the pending fence
has stopped dispatch and nothing is running. It ships **on**; a host can switch it off in its
untracked `config.toml`:

```toml
[scheduler.self_deploy]
enabled = true                      # the owner asked for this behaviour; left on by default
interval_s = 300                    # the row's cadence on first seed (>= 60)
retry_after_s = 900                 # at most one attempt per head per this window
max_attempts_per_head = 3           # then it stops and records self_deploy_failed
deploy_script = "bin/autofactory-deploy"  # relative to the running checkout's autofactory/
```

An unknown key refuses start naming itself. All of the trigger conditions are required:
`deploy-pending.json` is present (the daemon's hourly `deploy-check` raised it), the scheduler is
paused **or** no live stage run exists (the deploy script's own drain predicate: `stage_runs` with
status `running` or `triage`, or an `interrupted` run that never finished), no live
`deploy-in-progress.json` window holds the queue, and this head has attempts left and is past
`retry_after_s` since the last one. An unpaused factory with live work is refused with the run ids
named and retried on the next tick; a pending marker with no pending update is `in_sync`. A window
killed hard leaves its marker with a dead pid; that marker (or, with no readable pid, one past its
drain bound) does not block recovery.

The child runs in a transient `systemd-run --user --scope` when the user manager is available:
`autofactory-deploy` restarts `autofactory.service`, and a child inside that unit's cgroup would be
killed by the restart it is performing. Its stdout/stderr goes to
`<state_dir>/logs/self-deploy/<utc>-<head>.log` rather than a pipe, because the daemon reading a
pipe dies at that restart while the script is still finishing. The drain, fast-forward, restart,
verification and pause rule stay in the script: a pause the deploy did not create (a person, the
TUI, the queue viewer) stays in force, and the task itself never resumes or pauses anything.

The restart also kills the task that started the deploy, so the attempt is recorded before the spawn
and the outcome after it. A landed deploy is observed by the next daemon start: the running head
matches the recorded target, the row reads `updated <old>-><new>`, and the log line is
`self-deploy: updated <old>-><new>; deployed head <head>`. The Scheduled row always carries
`checked <utc>; last attempt <utc>; updated|refused: …|failed: …; deployed head <sha>`. After
`max_attempts_per_head` the task records one `self_deploy_failed` event naming the head and the
deploy's last lines and refuses further attempts for that head until a new head is pending.

## 6g. Fence recipes and the cutover gate

A fence may select a shipped arm instead of free-text commands: `autofactory fleet fence <node>...
--recipe @littlecedar/<name> --reason "<why>"` (or `tools/fleet-fence.py fence ... --recipe`).
The stored workload record is `{"kind":"sparkrun","name":"@littlecedar/<name>",
"recipe":"recipes/<lane>/<file>.yaml","recipe_revision":"<sha256 of the file bytes>",
"cluster":"<sparkrun cluster>"}`; it carries **no commands** — stop, start and the health/gone
checks are derived from the recipe at every use, on the fence's own hosts, as
`-H <hosts> --cluster <name>`. A recipe fence without a cluster is refused `cluster-missing`:
a bare `-H` launch is an anonymous cluster with the default distribution prefs, where
`skip_fan_out` is unset. `recipe-mixed` refuses a record that also carries commands.

The menu is sparkrun's own catalog: the daemon runs `sparkrun recipe list --registry littlecedar
--json` (its own `$HOME`), keeps `@littlecedar/` names whose `file` does not start `zz-`, and maps
each clone path onto `recipes/...` in `paths.repo_dir`. A non-zero exit, unparsable JSON, or an
empty menu is `400 catalog-unavailable` with sparkrun's stderr tail; there is no filesystem
fallback, and the board disables the form while the catalog cannot answer.

The stored revision is the approval watermark. Any drift — the file missing, archived, or its
sha256 changed (a container digest or model pin moved) — raises the gate whose exact text is
`RECIPE IN FENCE WILL BE REPLACED`. Drift never stops a running serve; the next start refuses with
`cutover-pending` and the gap fails with the gate open. The operator records a replacement from
the menu; **an edit is a cutover, never an inline restart**: it writes
`leases.pending_cutover_json` (`apply: next_gap`, or `now`). `Next Gap` applies after the gap's
stop has been proven, and `Now` stops, rewrites, restarts and health-checks immediately. One
transaction (`apply_fence_cutover`) rewrites recipe/revision/name/display, audits before/after in
`fence_audit_log`, and clears the pending row; the successful start's `closed` gap audit detail
names the booted `recipe=<path>@<sha>`.

Removing a fence needs `--force` when it holds a recipe serve or any non-cancelled gap. The rule
is derived from the daemon's own rows (not a display label): `release --force` /
`autofactory fleet unfence --force`, and the board's confirmation checkbox.

## 7. Versioning & Releases

- Check the running build with `./autofactory/bin/autofactory --version`; the
  board header and `GET /api/status` report the same version.
- Releases are cut from `main` by bumping only `autofactory/pyproject.toml`,
  moving the `Unreleased` entries in `autofactory/CHANGELOG.md` under the new
  version, running `uv lock`, and tagging the commit `autofactory-vX.Y.Z`.
  The full procedure and the SemVer policy live in `autofactory/AGENTS.md`.
- Upgrade a host with `git pull`,
  `uv sync --project autofactory --frozen --extra web`, and
  `systemctl --user restart autofactory.service`. `factory.db` migrates on
  open; back it up (`sqlite3 factory.db ".backup /tmp/factory-backup.db"`)
  before a MINOR, because pre-1.0 MINOR releases may change the schema.
