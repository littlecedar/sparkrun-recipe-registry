# Deploying the Pinned Checkout

> **Status 2026-12-08: the units run `~/.local/share/autofactory/code`.** Since the cutover a
> merged fix no longer reaches the daemon on its own. Activation is one audited command,
> `autofactory/bin/autofactory-deploy`, instead of an ad-hoc fetch/restart sequence.

The daemon and the logging daemon both start from the pinned checkout, not from the shared
development tree. That checkout stays clean on `main`, so a deploy is always a fast-forward:
the factory never sees uncommitted work and never runs half-landed code.

## Dry run first (the default)

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory-deploy
```

It prints the deployed commit and `origin/main` with their subjects, how many commits behind it
is, whether `autofactory/uv.lock` moved, how many stage runs are live, and the plan. It changes
nothing in the checkout and does not restart a unit. It exits 2 when the deployed tree is dirty,
when it is off `main`, or when it has local commits (a fast-forward is impossible).

## Apply

```bash
~/.local/share/autofactory/code/autofactory/bin/autofactory-deploy --apply
```

1. Fetch `origin/main`, then `git merge --ff-only` inside the deployed checkout only.
2. `uv sync --frozen --extra web --extra tui` when the lock changed between the two commits.
3. `systemctl --user daemon-reload`, then restart `autofactory-logs.service` and
   `autofactory.service`.
4. Verify: `/api/health` returns 200, `/api/status` reports `worktree.state == clean` at the new
   head, the state database's schema version matches the code's `SCHEMA_VERSION`, and ports 8420
   and 8422 listen.
5. Print one line, for example
   `PASS: 1beb1467 health=200 worktree=clean head=1beb1467 schema=12 ports=8420,8422`.

A restart kills live stage runs, so `--apply` refuses while any stage run is `running` and names
the count; `--force` proceeds anyway. When the checkout is already at `origin/main` the command
prints `PASS: already at origin/main` and restarts nothing.

## When verification fails

The command resets the checkout to the pre-deploy head, re-syncs if the lock moved, restarts both
units, and re-verifies. It then exits 1 with
`FAIL: deploy verification failed; rolled back to <old head>`. If even the rollback does not
verify, it exits 4 and names the pre-deploy copies to restore by hand:

```
~/.config/systemd/user/autofactory.service.bak-pre-deploy-*
~/.config/systemd/user/autofactory-logs.service.bak-pre-deploy-*
~/.config/autofactory/config.toml.bak-pre-deploy-*
```

The command never edits the unit files or `config.toml`; a change to those paths is a separate,
deliberate edit.

## Overrides

| Variable | Default |
|---|---|
| `AUTOFACTORY_DEPLOY_DIR` | `~/.local/share/autofactory/code` |
| `AUTOFACTORY_DEPLOY_STATE_DIR` | `~/.local/share/autofactory` |
| `AUTOFACTORY_DEPLOY_HEALTH_URL` | `http://127.0.0.1:8420/api/health` |
| `AUTOFACTORY_DEPLOY_UNITS` | `autofactory-logs.service autofactory.service` |
| `AUTOFACTORY_DEPLOY_PORTS` | `8420 8422` |

`autofactory/tests/test_deploy_script.py` exercises the dry-run report and every refusal against a
throwaway origin; those paths never reach systemd, `uv`, or the live state directory.
