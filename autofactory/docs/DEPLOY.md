# Deploying the Pinned Checkout

> **Status 2026-12-08: the units run `~/.local/share/autofactory/code`.** Since the cutover a
> merged fix no longer reaches the daemon on its own, and system code never restarts under live
> work. Activation is one audited command, `autofactory/bin/autofactory-deploy`: pause the
> scheduler, let in-flight work drain, restart, then resume the state it was in.

The daemon and the logging daemon both start from the pinned checkout, not from the shared
development tree. That checkout stays clean on `main`, so a deploy is always a fast-forward:
the factory never sees uncommitted work and never runs half-landed code.

## The rule

Whenever system code changes are waiting for a restart, the sequence is:

1. **Pause** the scheduler through the API, recording whether it was paused already.
2. **Drain under a proven fence**: after the pause response, the drain requires two consecutive
   polls with no running stage run, then a short settle, then one more fence-and-zero check. Any
   stage run that *started after the pause* proves the dispatch fence failed: the command aborts
   before the restart, names that run (id, item, stage, start), and kills nothing.
3. **Fast-forward** the deployed checkout, syncing the venv when `autofactory/uv.lock` moved.
4. **Install and enable** the hourly `autofactory-deploy-check.timer` from the deployed checkout.
5. **Restart** both units.
6. **Verify**, record the deployed head in `<state_dir>/deploy-state.json`, clear any
   `<state_dir>/deploy-pending.json`, then **resume** the scheduler — only when it was running before
   and `--no-resume` was not asked for.

## Dry run first (the default)

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory-deploy
```

It prints the deployed commit and `origin/main` with their subjects, how many commits behind it
is, whether the lock moved, the current live stage-run count, whether the scheduler is paused,
the drain bound, and the plan — for example
`dry-run: would pause, drain 3 live stage run(s) (bound 2700s), fast-forward, uv sync --frozen,
daemon-reload, restart both units, verify, resume the scheduler`. It changes nothing and does not
restart a unit. It exits 2 when the deployed tree is dirty, when it is off `main`, or when it has
local commits (a fast-forward is impossible).

## Apply

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory-deploy --apply
```

1. Pause the scheduler via `POST /api/scheduler/pause` (the prior paused state is recorded from
   `/api/status`).
2. Poll the state database until no stage run is `running` on two consecutive polls (every
   `AUTOFACTORY_DEPLOY_POLL_SECONDS`, default 15), settle for
   `AUTOFACTORY_DEPLOY_SETTLE_SECONDS` (default 2), then re-check the fence and the count. A run
   that started after the pause aborts the deploy before the restart, with its identity printed;
   at `AUTOFACTORY_DEPLOY_DRAIN_SECONDS` (default 2700, 45 minutes) the bound prints one `FAIL:`
   line and deploys nothing. Because the pause freezes dispatch, a post-pause start is a fence
   bug, never normal work.
3. `git merge --ff-only` inside the deployed checkout only, then
   `uv sync --frozen --extra web --extra tui` when the lock changed.
4. Install `autofactory-deploy-check.service` and `.timer` from
   `autofactory/systemd/` into `~/.config/systemd/user/`, then `systemctl --user daemon-reload` and
   `systemctl --user enable --now autofactory-deploy-check.timer`.
5. `systemctl --user restart` `autofactory-logs.service` and `autofactory.service`.
6. Audit the fence again: a post-pause run that came back `interrupted` was cut by the stop, so
   the command prints the run and fails with the scheduler paused rather than hiding it.
7. Verify: `/api/health` returns 200, `/api/status` reports `worktree.state == clean` at the new
   head, the state database's schema version matches the code's `SCHEMA_VERSION`, ports 8420 and
   8422 listen, and `autofactory-deploy-check.timer` is active.
8. Record the deployed head in `<state_dir>/deploy-state.json`, remove
   `<state_dir>/deploy-pending.json`, then print one line, for example
   `PASS: 1beb1467 health=200 worktree=clean head=1beb1467 schema=12 ports=8420,8422 timer=active`,
   and resume the scheduler.

`--no-resume` leaves the scheduler paused at the end (maintenance windows). The scheduler is never
resumed when it was already paused before the command ran.

When the checkout is already at `origin/main`, a dry run prints `PASS: already at origin/main` and
changes nothing. `--apply` there is the activation/bootstrap path: it installs and enables the check
timer, records the deployed head, clears any pending marker, and prints
`PASS: already at origin/main (<sha>); deploy state recorded, check timer active`. Run it once after
the first deploy that lands this script, because the previous deploy was executed by the old script
and could not install the timer itself.

## The deploy-pending fence

A deploy restart is not the only way the deployed checkout and `origin/main` can disagree: when a
fix merges while the daemon keeps running, nothing stopped the old code from dispatching the next
item. Two small state files close that gap: the deploy command owns the deployed-head record and is
the only thing that clears a pending marker; the check writes that marker automatically.

| File | Writer | Contents |
|---|---|---|
| `<state_dir>/deploy-state.json` | `autofactory-deploy --apply` after a proven activation | `deployed_head`, `recorded_at` |
| `<state_dir>/deploy-pending.json` | `autofactory deploy check` when the heads differ | `deployed_head`, `main_head`, `detected_at` |

The checker is the single small command

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory deploy check
```

It compares the recorded head with `git ls-remote origin refs/heads/main`, writes the pending marker
when they differ, removes it when the deployed head covers main, and prints one line:
`deploy check: up to date (deployed <sha> = origin/main)` (exit 0),
`deploy check: update pending (deployed <sha>, main <sha>)` (exit 1), or
`deploy check: cannot prove: <error>` (exit 2). A missing or malformed `deploy-state.json` writes an
error marker before exiting 2, so the fence fails closed rather than open; a remote-lookup failure
leaves any existing marker untouched and invents none, so a GitHub blip cannot fence the factory.

**What runs it:** `autofactory-deploy-check.timer`
(`OnCalendar=hourly`, `Persistent=true`), whose oneshot
`autofactory-deploy-check.service` runs the command from the deployed checkout. It is the only
scheduled unit for this check; the daemon never shells out to git on a tick. The deploy command
installs and enables both units from `autofactory/systemd/` and fails verification when the timer is
not active.

The daemon reads only the marker, on every scheduler tick. While it exists, new stage dispatch is
refused with the stable reason `deploy_pending`; the owner-gate resolver and the merge/repair
queueing pass still run, and queued items report `deploy_pending` rather than starvation. Health and
the board show `update pending: deployed <sha>, main <sha>`; a malformed marker fails closed and its
read error is named in health. A deploy that advances the recorded head clears it; no worker may
resume or clear it by hand. The command is the whole interface: a future scheduled-task feature can
invoke the same `autofactory deploy check` path unchanged.

### Marker schema and importable API (stable)

Any scheduled deploy-check handler binds to `autofactory/deploy.py`; do not write a second fence.

| File | JSON object |
|---|---|
| `<state_dir>/deploy-state.json` | `{"deployed_head": "<git sha>", "recorded_at": "<UTC ISO-8601>"}` |
| `<state_dir>/deploy-pending.json` (pending) | `{"deployed_head": "<git sha>", "main_head": "<git sha>", "detected_at": "<UTC ISO-8601>"}` |
| `<state_dir>/deploy-pending.json` (fail-closed) | `{"error": "<sentence naming the unreadable state/marker>", "detected_at": "<UTC ISO-8601>"}` |

Git shas are full lowercase hex (`[0-9a-f]{7,64}` is accepted on read). The importable API is
`autofactory.deploy`: `check_deploy_pending(state_dir, repo_dir)` performs the compare and the
write/clear, returning a `DeployFence` and raising `DeployCheckError` when it cannot prove the
comparison; `read_deploy_pending(path)` parses for the daemon without raising (a malformed file is
`pending=True` with `error`); `clear_deploy_pending(path)` removes the marker; `write_deploy_pending(path,
deployed_head, main_head, detected_at)` is the single atomic writer; `read_deploy_state(path)`
returns the recorded head and raises on missing/malformed state.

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

The command never edits the unit files or `config.toml`; a change to those paths is a separate,
deliberate edit.

## Self-check

```bash
autofactory-deploy --self-check
```

It walks the real sequence with the executors recording instead of running, and prints one PASS
line per case: resume after verify, a scheduler that was already paused stays paused, `--no-resume`
stays paused, a lock change syncs between the fast-forward and the check-timer install, the
deployed head is recorded after verify, and a fence breach aborts with no restart at all. No
service, API, or git state is touched.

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