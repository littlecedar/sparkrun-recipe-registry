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
4. **Restart** both units.
5. **Verify**, then **resume** the scheduler — only when it was running before and `--no-resume`
   was not asked for.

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
4. `systemctl --user daemon-reload`, then restart `autofactory-logs.service` and
   `autofactory.service`.
5. Audit the fence again: a post-pause run that came back `interrupted` was cut by the stop, so
   the command prints the run and fails with the scheduler paused rather than hiding it.
6. Verify: `/api/health` returns 200, `/api/status` reports `worktree.state == clean` at the new
   head, the state database's schema version matches the code's `SCHEMA_VERSION`, and ports 8420
   and 8422 listen.
7. Print one line, for example
   `PASS: 1beb1467 health=200 worktree=clean head=1beb1467 schema=12 ports=8420,8422`, then resume
   the scheduler.

`--no-resume` leaves the scheduler paused at the end (maintenance windows). The scheduler is never
resumed when it was already paused before the command ran.

When the checkout is already at `origin/main` the command prints `PASS: already at origin/main`
and restarts nothing.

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
stays paused, a lock change syncs between the fast-forward and the restart, and a fence breach
aborts with no restart at all. No service, API, or git state is touched.

The `--apply` tests in `autofactory/tests/test_deploy_script.py` drive the real script against a
stub API and a stub `systemctl`; one of them spawns a stage run inside the poll-then-restart
window and proves no restart happens, while the unfenced predecessor restarts and passes.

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