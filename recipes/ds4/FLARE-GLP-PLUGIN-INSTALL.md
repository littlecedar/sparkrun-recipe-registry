# Install the flare-glp runtime plugin

The weightless Flare recipe uses the registry's runtime plugin `flare-glp`
(`plugins/flare_glp_runtime.py`), derived from the shipped `sparkrun-flare`
plugin. It owns the structured Flare argv, the rank-0 `flare-glp-proxy`
sidecar, GLP steering defaults, and coordinated shutdown. It is distinct from
the default-managed `flare` runtime and does not replace or collide with it.

Install it on the host that runs `sparkrun`, not inside the serving containers.
The plugin distribution requires sparkrun `>=0.4.2a0,<0.5` and Python `>=3.12`.
The recipe and its GLP core/staging artifacts are described in
[the Flare weightless runbook](https://github.com/littlecedar/hyperflare-inference/blob/main/docs/flare-dsv41-weightless.md).

## Managed install (recommended)

Install the registry's plugin distribution into sparkrun's managed store:

```sh
sparkrun plugins add https://github.com/littlecedar/sparkrun-recipe-registry --trust --enable
```

From a local clone (the path must be a Git repository):

```sh
sparkrun plugins add <path-to-clone> --trust --enable
```

The default ref is `main`; add `--ref <branch|tag|commit>` to pin one. The
managed copy lives under sparkrun's configuration directory and survives
`sparkrun update`. Refresh it after plugin code lands:

```sh
sparkrun plugins update sparkrun-recipe-registry-plugins
```

## Alternative: editable install from a clone

Use this when edits to `plugins/` in this clone should take effect without
reinstalling. Do not enable both routes at once: both register runtime
`flare-glp` and conflict.

From the clone:

```sh
python3 tools/ensure-sparkrun-plugins.py
sparkrun plugins enable flare_glp_runtime
```

If `ensure-sparkrun-plugins.py` reports the distribution already present, the
editable entry point list may be stale; reinstall it with:

```sh
SPARKRUN_PY="$(sed -n '1s/^#!//p' "$(command -v sparkrun)")"
uv pip install --python "$SPARKRUN_PY" --config-settings editable_mode=compat -e plugins
```

A git-channel `sparkrun update` recreates the tool environment and drops the
editable install, so rerun `python3 tools/ensure-sparkrun-plugins.py` after an
update.

## Verify

```sh
sparkrun plugins list --all
```

The editable route shows `flare_glp_runtime` with `SOURCE=installed` and
`STATE=enabled`; the managed route shows the registry distribution as
`SOURCE=external`/`enabled`. Then validate the recipe from a clone:

```sh
sparkrun recipe validate recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml
```

Validation must not report `unknown-runtime` for `flare-glp`. A dry run should
show `Runtime: flare-glp` and generate the `flare-glp-supervisor` command with
loopback Flare (`127.0.0.1:18000`) and `flare-glp-proxy` on `0.0.0.0:8000`.

## Troubleshooting

- **`Unknown runtime: flare-glp`.** Check `sparkrun plugins list --all` in the
  same `HOME` as the launch. If the row is missing, install the plugin; if it is
  disabled, enable the distribution or entry point named above. If a managed
  row says external loading is disabled, run
  `sparkrun setup features enable core.external_plugins`.
- **`COMPATIBILITY=incompatible`.** Move sparkrun into `>=0.4.2a0,<0.5`.
- **`Conflicting runtime_name 'flare-glp'`.** Both install routes are enabled.
  Keep one: remove the managed copy with
  `sparkrun plugins remove sparkrun-recipe-registry-plugins --yes`, or disable
  `flare_glp_runtime`.
- **Editable install vanished after `sparkrun update`.** Rerun
  `python3 tools/ensure-sparkrun-plugins.py`, then enable `flare_glp_runtime`.
