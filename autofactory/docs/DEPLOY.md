# Deploying the Pinned Checkout

> **Status 2026-12-08: the units run `~/.local/share/autofactory/code`.** Since the cutover a
> merged fix no longer reaches the daemon on its own, and system code never restarts under live
> work. Activation is one audited command, `autofactory/bin/autofactory-deploy`: pause the
> scheduler, let in-flight work drain, restart, then resume the state it was in.

The daemon and the logging daemon both start from the pinned checkout, not from the shared
development tree. That checkout stays on `main` with no tracked edits, so a deploy is always a
fast-forward and the factory never runs half-landed code. Untracked scratch files are tolerated and
reported: a non-colliding untracked file stays in place, while an untracked file whose path the
incoming tree tracks is moved to `<state_dir>/deploy-untracked/<stamp>-<pid>/` before the
fast-forward, never deleted.

## The rule

Whenever system code changes are waiting for a restart, the sequence is:

1. **Pause** the scheduler through the API as `autofactory-deploy`, recording whether it was
   paused already. When the queue is already paused, the deploy posts no pause at all: it leaves
   the operator's actor and reason untouched and records its drain fence under `drain` in
   `deploy-state.json` instead. The pause call is idempotent: if its HTTP request times out, the
   deploy re-reads `/api/status` (falling back to `scheduler-state.json` and recent paused events)
   and continues the drain only when the pause is attributed to `autofactory-deploy` with its
   drain reason; any other pause or real HTTP error still refuses the restart.
2. **Drain under a proven fence**: after the pause response, the drain requires two consecutive
   polls with no running stage run, then a short settle, then one more fence-and-zero check. Any
   stage run that *started after the pause* proves the dispatch fence failed: the command aborts
   before the restart, names that run (id, item, stage, start), and kills nothing.
3. **Fast-forward** the deployed checkout after moving any untracked file that collides with an
   incoming tracked path into `<state_dir>/deploy-untracked/`, syncing the venv when
   `autofactory/uv.lock` moved.
4. **Restart** both units.
5. **Verify**, record the deployed head in `<state_dir>/deploy-state.json`, clear any
   `<state_dir>/deploy-pending.json`, then **resume** the scheduler — only when `--no-resume` was
   not asked for and the pause in force is the deploy's own (`autofactory-deploy`): either it was
   running before, or the pause is a leftover from an aborted window. A pause a human set
   (`operator` or the TUI) is left for the human; the daemon refuses a worker lifting it.

## Dry run first (the default)

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory-deploy
```

It prints the deployed commit and `origin/main` with their subjects, how many commits behind it
is, whether the lock moved, the current live stage-run count, whether the scheduler is paused,
the drain bound, and the plan — for example
`dry-run: would pause, drain 3 live stage run(s) (bound 2700s), fast-forward, uv sync --frozen,
daemon-reload, restart both units, verify, resume the scheduler`. Untracked files are counted and
named; colliding ones are listed with the planned move. It changes nothing and does not restart a
unit. It exits 2 when the deployed tree has tracked modifications, when it is off `main`, or when it
has local commits (a fast-forward is impossible).

## Apply

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory-deploy --apply
```

1. Pause the scheduler via `POST /api/scheduler/pause` (the prior paused state is recorded from
   `/api/status`). When the queue is already paused, no pause is posted: the operator's actor and
   reason stay exactly as they are, and the drain fence is recorded under `drain` in
   `deploy-state.json`. If the pause request times out, the deploy re-reads the scheduler state
   (and paused events) and continues only when the pause is attributed to `autofactory-deploy`
   with the requested drain reason; a real HTTP error or someone else's pause refuses the restart.
2. Poll the state database until no stage run is live (`running` or `triage`) on two consecutive polls (every
   `AUTOFACTORY_DEPLOY_POLL_SECONDS`, default 15), settle for
   `AUTOFACTORY_DEPLOY_SETTLE_SECONDS` (default 2), then re-check the fence and the count. A run
   that started after the pause aborts the deploy before the restart, with its identity printed;
   at `AUTOFACTORY_DEPLOY_DRAIN_SECONDS` (default 2700, 45 minutes) the bound prints one `FAIL:`
   line and deploys nothing. Because the pause freezes dispatch, a post-pause start is a fence
   bug, never normal work. A triage turn is live work: it holds the item and the omp process, so it
   holds the drain and its start after the pause is a fence breach.
3. `git merge --ff-only` inside the deployed checkout only, then
   `uv sync --frozen --extra web --extra tui` when the lock changed.
4. `systemctl --user restart` `autofactory-logs.service` and `autofactory.service`.
5. Audit the fence again: a post-pause run that came back `interrupted` was cut by the stop, so
   the command prints the run and fails with the scheduler paused rather than hiding it.
6. Verify: `/api/health` returns 200, `/api/status` reports the new head with no tracked
   modifications (`worktree.tracked_dirty` false; untracked files alone pass), the state
   database's schema version matches the code's `SCHEMA_VERSION`, ports 8420 and
   8422 listen, and the in-daemon `deploy-check` scheduled task exists, is enabled, and has a
   next run (probed through `/api/scheduled-tasks`, not assumed).
7. Record the deployed head in `<state_dir>/deploy-state.json`, remove
   `<state_dir>/deploy-pending.json`, then print one line, for example
   `PASS: 8ec756b1126e health=200 worktree=clean head=8ec756b1 schema=14 ports=8420,8422 timer=next@2026-12-09T03:09:14Z`,
   and resume the scheduler. `timer=` is the probed next run of the in-daemon `deploy-check`
   task; missing, disabled or never-scheduled fails the verification.

`<state_dir>/deploy-in-progress.json` (`fence_at`, `from_sha`, `to_sha`, `drain_bound_s`, `pid`;
atomic, written before the pause and removed on any exit) is what the watch reads to keep a
deploy's in-flight drain quiet; with no marker, or past its bound, the pause is critical.

`--no-resume` leaves the scheduler paused at the end (maintenance windows). The scheduler is never
resumed over a pause a person or another actor set. A pause the deploy itself left behind when an
earlier window aborted (actor `autofactory-deploy`, reason starting `autofactory-deploy: drain
before restart`) is its own state: a later successful window logs it and clears it.

When the checkout is already at `origin/main`, a dry run prints `PASS: already at origin/main` and
changes nothing; if the only pause in force is the deploy's own leftover, it adds
`dry-run: would resume the deploy's leftover pause`. `--apply` there records the deployed head,
clears any pending marker, and — again only for its own leftover — resumes the scheduler and
prints `resume: cleared the deploy's leftover pause`, then
`PASS: already at origin/main (<sha>); deploy state recorded`.

`autofactory deploy update` is the same `--apply` path from the CLI: it refuses with exit 2
and one line naming `<state_dir>/deploy-pending.json` when no update is pending, and
`--dry-run` prints the target sha, marker path and unit names without changing anything.
Otherwise it runs the deployed checkout's `autofactory-deploy --apply` and returns its exit
code.

## The deploy-pending fence

A deploy restart is not the only way the deployed checkout and `origin/main` can disagree: when a
fix merges while the daemon keeps running, nothing stopped the old code from dispatching the next
item. One small state file closes that gap: the deploy command clears it after a proven activation,
the daemon's own ten-minute `deploy-check` scheduled task raises it, and the deploy command is still
the only writer that clears it. An advance needs a deploy only when it changes
`autofactory/autofactory/**`, `autofactory/bin/**`, `autofactory/systemd/**`,
`autofactory/pyproject.toml` or `autofactory/uv.lock`; docs/recipes-only advances keep the recorded
deployed head as the true code identity and clear the pending comparison without a restart.

| File | Writer | Contents |
|---|---|---|
| `<state_dir>/deploy-state.json` | `autofactory-deploy --apply` after a proven activation | `deployed_head`, `recorded_at` |
| `<state_dir>/deploy-pending.json` | the daemon's `deploy-check` task (or the manual command below) | `deployed_head`, `main_head`, `detected_at` |
| `<state_dir>/deploy-remote-main.json` | `deploy check`/`deploy update`/the `deploy-check` task | `main_head`, `checked_at`, plus the compared `deployed_head`, `pending` and optional `reason` |

**What runs it:** the seeded `deploy-check` scheduled task, in the daemon, every ten minutes
(`interval_s=600`, `timeout_s=120`, due at startup; a row still at the old 3600 s seed migrates
once). It compares the daemon's pinned code identity
(`AUTOFACTORY_CODE_HEAD` else `git rev-parse HEAD`) with `git ls-remote origin refs/heads/main` and
checks that the serving worktree is clean. A dirty worktree, or a deploy-relevant path changing
between the deployed head and `origin/main`, raises the marker and finishes `behind`; a
docs/recipes-only advance finishes `in_sync`, clears any pending marker as `no_deploy_change`, and
keeps the recorded deployed head. Path proof diffs `deployed..origin/main` locally and runs one
bounded `git fetch origin refs/heads/main` when the target object is missing; an unprovable scope
fails closed as `behind`. An unreachable origin or unknown worktree finishes `unknown` and changes
nothing. When the heads match, the marker is cleared only on evidence that changed since it was
raised (a new process signature, or different heads). The check has its own
worker, and a per-task timeout keeps a slow `ls-remote` from stalling the tick; while a deploy
window is live it refuses and leaves the marker alone. Disabling the task stops new raises; an
existing pending marker keeps refusing.

The manual path still exists for an operator:

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory deploy check
```

It compares the recorded `deploy-state.json` head with the remote and prints one line:
`deploy check: up to date (deployed <sha> = origin/main)` or
`deploy check: no deploy pending (deployed <sha>, main <sha>)` for a docs/recipes-only advance
(exit 0), `deploy check: update pending (deployed <sha>, main <sha>)` (exit 1), or
`deploy check: cannot prove: <error>` (exit 2). A missing or malformed `deploy-state.json` writes an
error marker before exiting 2, so the fence fails closed rather than open; a remote-lookup failure
leaves any existing marker untouched and invents none, so a GitHub blip cannot fence the factory.

`autofactory deploy update` uses the same comparison, so it no longer needs the pending marker to
exist: `--dry-run` prints `deploy update: pending (deployed <sha>, main <sha>)` and exits 0; a
refusal prints `deploy update: no pending deploy (deployed <sha>, main <sha>)` and exits 2. The
marker is only a secondary hint when the revision comparison cannot run — the command says so and
deploys the marker's pair.

The daemon reads only the marker, on every scheduler tick. While it exists, stage, support and merge
dispatch is refused with the stable reason `deploy_pending`; the owner-gate resolver still runs,
in-flight runs finish, and queued items report `deploy_pending` rather than starvation. Health and
the board show `update pending: <deployed> → <main>` from `update_pending`; a malformed marker fails
closed and its read error is named in health. A deploy that a new daemon process proves clears it;
no worker may resume or clear it by hand.

**The seeded `self-deploy` task is what acts on a pending marker with no operator.** It needs no
pause: it runs `autofactory-deploy --apply` when the factory is paused, or when it is unpaused and
no stage run is live (the script's own drain predicate — `stage_runs` with status `running` or
`triage`, or an `interrupted` run that never finished). Live work refuses the attempt with the run
ids named and is retried on the next tick. The task never pauses or resumes the scheduler; the
script's own pause covers the drain and restores the state it found (see OPERATIONS.md §6f).

### One answer to "is an update pending"

`autofactory.deploy.update_pending(state_dir, repo_dir, refresh=...)` is the only comparison:
`deploy check`, `deploy update`, `GET /api/status` (`update_pending`), the health banner, the web
badge and the queue viewer all read it. Its result is `{pending, deployed, target, source,
checked_at, reason}` where `pending` is true only for a deploy-relevant path change and `source` is
`revision` (the recorded head against `origin/main`), `marker` (the revision check failed, the
marker says pending), or `none` (with a reason). A docs/recipes-only advance reports
`pending=false`, keeps `deployed` as the true code identity, and carries the non-deploy reason;
`deploy-state.json` is never rewritten to the docs head.

`refresh=True` runs a bounded `git ls-remote` (`REMOTE_TIMEOUT_S`, 15 s), classifies
`deployed..origin/main` by changed paths (one bounded fetch when the target object is missing), and
updates `deploy-remote-main.json` with the remote tip and the verdict against the recorded deployed
head; `refresh=False` reads only that cache, so a request path never shells out to git or stalls on
the network while keeping the same ahead/behind/path-gated answer (a rolled-back remote stays
not-pending, a cache written for another deployed head is stale rather than a pending claim, and an
unprovable path scope fails closed as pending). The cache is filled
by the ten-minute `deploy-check` task and the CLI commands; a missing cache is `source: "none"` with
a reason, never a crash. `/api/status` reads the deploy files directly rather than a cached health
snapshot, so the web badge and queue viewer cannot disagree on update state.

### Marker schema and importable API (stable)

Any scheduled deploy-check handler binds to `autofactory/deploy.py`; do not write a second fence.

| File | JSON object |
|---|---|
| `<state_dir>/deploy-state.json` | `{"deployed_head": "<git sha>", "recorded_at": "<UTC ISO-8601>"}` |
| `<state_dir>/deploy-pending.json` (pending) | `{"deployed_head": "<git sha>", "main_head": "<git sha>", "detected_at": "<UTC ISO-8601>"}` |
| `<state_dir>/deploy-pending.json` (fail-closed) | `{"error": "<sentence naming the unreadable state/marker>", "detected_at": "<UTC ISO-8601>"}` |
| `<state_dir>/deploy-remote-main.json` | `{"main_head": "<git sha>", "checked_at": "<UTC ISO-8601>"}` |

Git shas are full lowercase hex (`[0-9a-f]{7,64}` is accepted on read). The importable API is
`autofactory.deploy`: `update_pending(state_dir, repo_dir, refresh=...)` is the one comparison
(never raises; see above); `check_deploy_pending(state_dir, repo_dir)` performs the compare and the
write/clear, returning a `DeployFence` and raising `DeployCheckError` when it cannot prove the
comparison; `read_deploy_pending(path)` parses for the daemon without raising (a malformed file is
`pending=True` with `error`); `clear_deploy_pending(path)` removes the marker; `write_deploy_pending(path,
deployed_head, main_head, detected_at)` is the single atomic writer; `read_deploy_state(path)`
returns the recorded head and raises on missing/malformed state; `read_remote_main(state_dir)` and
`write_remote_main(state_dir, head, checked_at, deployed_head=..., pending=..., reason=...)` own the
cached remote tip.

## When verification fails

The command resets the checkout to the pre-deploy head, re-syncs if the lock moved, restores the
pre-deploy unit and config copies, restarts both units, leaves the scheduler paused, and prints
one line: `FAIL: verification failed; rolled back to <old head>, restored the pre-deploy backups,
scheduler left paused`. It exits 1.

The backups it restores are, when present:

```
~/.config/systemd/user/autofactory.service.bak-pre-deploy-*
~/.config/systemd/user/autofactory-logs.service.bak-pre-deploy-*
~/.config/autofactory/config.toml.bak-pre-deploy-*
```

The command never edits the unit files or `config.toml`, and it never rewrites or lifts a pause the
operator already held: its own drain pause is written as `autofactory-deploy` with a reason naming
the head transition, and the resume step reads the daemon's status for the pause in force and only
lifts that actor's pause. A pause recorded for `operator`/`tui` stays paused and keeps its actor and
reason, while the deploy's own `deploy-state.json` records `drain.prior_paused`, `drain.prior_actor`,
`drain.prior_reason` and `drain.fence_at`. A change to the units or `config.toml` stays a separate,
deliberate edit.

## Self-check

```bash
autofactory-deploy --self-check
```

It walks the real sequence with the executors recording instead of running, and prints one PASS
line per case: resume after verify, a scheduler that was already paused stays paused, `--no-resume`
stays paused, a lock change syncs between the fast-forward and the restart, the deployed head is
recorded after verify, and a fence breach aborts with no restart at all. No service, API, or git
state is touched.

The `--apply` tests in `autofactory/tests/test_deploy_script.py` drive the real script against a
stub API and a stub `systemctl`; one of them spawns a stage run inside the poll-then-restart
window and proves no restart happens, while the unfenced predecessor restarts and passes. Others
prove a pending marker is cleared and the state file records the new head.

## Overrides

| Variable | Default |
|---|---|
| `AUTOFACTORY_DEPLOY_DIR` | `~/.local/share/autofactory/code` |
| `AUTOFACTORY_DEPLOY_STATE_DIR` | `~/.local/share/autofactory` |
| `AUTOFACTORY_DEPLOY_HEALTH_URL` | `http://127.0.0.1:8420/api/health` |
| `AUTOFACTORY_DEPLOY_API` | derived from the health URL |
| `AUTOFACTORY_DEPLOY_UNITS` | `autofactory-logs.service autofactory.service` |
| `AUTOFACTORY_DEPLOY_PORTS` | `8420 8422` |
| `AUTOFACTORY_DEPLOY_DRAIN_SECONDS` | `2700` |
| `AUTOFACTORY_DEPLOY_POLL_SECONDS` | `15` |
| `AUTOFACTORY_DEPLOY_SETTLE_SECONDS` | `2` |

`autofactory/tests/test_deploy_script.py` exercises the dry-run report, every refusal, and the
self-check ordering against a throwaway origin; those paths never reach systemd, `uv`, or the live
state directory.