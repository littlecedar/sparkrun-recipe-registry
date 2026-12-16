# Install the Aneda runtime plugin

The Aneda recipes use a sparkrun runtime named `aneda` that lives in this repository as an
out-of-tree plugin (`plugins/aneda_runtime.py`), not inside sparkrun itself. Without the
plugin, sparkrun rejects an Aneda recipe with `Unknown runtime: aneda`.

Install it on the host that runs sparkrun, not inside the serving containers. The plugin
requires sparkrun `>=0.4.2a0,<0.5` and Python `>=3.12` (verified on
`sparkrun 0.4.4-alpha+g9ea2628`). The recipes themselves need four GB10 nodes and their
model and steering-vector artifacts; see the
[Aneda reference](ANEDA-WEIGHTLESS-PICOM.md).

## Managed install (recommended)

Install the plugin from the repository into sparkrun's managed plugin store:

```sh
sparkrun plugins add https://github.com/littlecedar/sparkrun-recipe-registry --trust --enable
```

From a local clone (the path must be a Git repository):

```sh
sparkrun plugins add <path-to-clone> --trust --enable
```

`--trust` grants source trust without an interactive prompt; omit it to review the prompt.
`--enable` marks the plugin enabled. The command also turns on `core.external_plugins` when
needed. The default ref is `main`; add `--ref <branch|tag|commit>` to pin one.

The managed copy lives under your sparkrun configuration directory and survives
`sparkrun update`. Refresh it after newer plugin code lands in the repository:

```sh
sparkrun plugins update sparkrun-recipe-registry-plugins
```

## Alternative: editable install from a clone

Use this when edits to `plugins/` in this clone should take effect without reinstalling. Do
not enable both routes at once: both register runtime `aneda` and conflict.

From the clone:

```sh
python3 tools/ensure-sparkrun-plugins.py
sparkrun plugins enable aneda_runtime
```

The first command installs `plugins/` editable into the sparkrun tool environment when it is
missing; it finds that environment from the `sparkrun` launcher. A git-channel
`sparkrun update` recreates the tool environment and drops the editable install, so re-run
the command after an update.

## Verify

```sh
sparkrun plugins list --all
```

A working managed install shows `sparkrun-recipe-registry-plugins` with `SOURCE=external`,
`STATE=enabled`, and `COMPATIBILITY=compatible`. A working editable install shows
`aneda_runtime` with `SOURCE=installed`, `STATE=enabled`, and `COMPATIBILITY=compatible`.

```sh
sparkrun plugins list --check
```

For the managed plugin this runs load validation and reports `Load check: passed`. The
editable entry point is not part of that managed-plugin check.

To confirm the runtime resolves, validate an Aneda recipe from a clone:

```sh
sparkrun recipe validate recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml
```

Validation must not report `unknown-runtime` for `aneda`.

## Troubleshooting

- **`Unknown runtime: aneda`.** Check `sparkrun plugins list --all` in the same `HOME` as the
  launch. If the row is missing, install the plugin. If `STATE=disabled`, enable the row:
  `sparkrun plugins enable sparkrun-recipe-registry-plugins` for the managed route, or
  `sparkrun plugins enable aneda_runtime` for the editable route. If the managed row reports
  external plugin loading disabled, run `sparkrun setup features enable core.external_plugins`.
- **`COMPATIBILITY=incompatible`.** Move sparkrun into `>=0.4.2a0,<0.5`. Run
  `sparkrun plugins list --all --json` to read the compatibility reasons.
- **`Conflicting runtime_name 'aneda'`.** Both routes are enabled. Keep one: remove the
  managed copy with `sparkrun plugins remove sparkrun-recipe-registry-plugins --yes`, or
  disable the editable row with `sparkrun plugins disable aneda_runtime`.
- **`already installed` on `plugins add`.** Update it with
  `sparkrun plugins update sparkrun-recipe-registry-plugins`, or remove it and add it again.
- **Editable install vanished after `sparkrun update`.** Re-run
  `python3 tools/ensure-sparkrun-plugins.py` from the clone.
