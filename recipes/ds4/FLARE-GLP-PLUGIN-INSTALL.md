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
sparkrun recipe validate recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml
```

Validation must not report `unknown-runtime` for `flare-glp`. A dry run should
show `Runtime: flare-glp` and generate the `flare-glp-supervisor` command with
loopback Flare (`127.0.0.1:18000`) and `flare-glp-proxy` on `0.0.0.0:8000`.

## Request logging and trusted proxies

The proxy writes two plain single-line `flare-glp-proxy: request ...` and
`flare-glp-proxy: response ...` records per request to stderr. The supervisor
inherits stderr into `/tmp/sparkrun_serve.log`, so `sparkrun logs <recipe>`
(`-n` and `-f`) shows them verbatim beside Flare output; no JSONL or rotated
file is created. The landing record carries `rid`, `rid_source`, `peer`,
`client`, `client_source`, `trusted_peer`, sanitized `forwarded_headers`, the
quoted request line (path only, query stripped), `model`, `steered`,
`steering_scale`, and `request_bytes`; the completion record carries `status`,
`outcome`, `streaming`, `reply_bytes`, `duration_ms`, and an optional closed
`error` code. WS `/v1/responses` logs a handshake pair and one pair per
`response.create` turn with `turn=<n>` and the same `rid`. Bodies, prompts,
query strings, cookies, `Authorization`, `X-Api-Key`, and other headers are
never logged; generated `fgp-<pid>-<counter>` request IDs are log-only and are
never forwarded upstream or echoed in response headers.

Logging is on by default. Set `request_log: false` in recipe defaults to render
`--no-request-log` while keeping the same image. The default `no_log_path` list is
`[/metrics, /health, /v1/models]`; replace it with another list of exact URL paths
to suppress selected request and completion records. When `sparkrun proxy` runs on
the same control host, the plugin detects it and passes the control node's
source IP toward the serving endpoint in `--trusted-proxies`, enabling the
literal header precedence `Forwarded` > `X-Real-IP` > `X-Client-IP` >
`X-Forwarded-For`. Without a running local sparkrun proxy the flag is omitted
and the proxy assumes direct requests; untrusted forwarding headers are still
logged sanitized in `forwarded_headers` so spoofing or a remote proxy shows as
a `peer`/`client` discrepancy. The full format, caps, and precedence rules are
in
[`LITTLECEDAR-HYPERFLARE-GLP.md`](LITTLECEDAR-HYPERFLARE-GLP.md#request-logging).

## Browser origin policy

Flare v0.7.10 enforces browser `Origin` and `Sec-Fetch-Site` checks on serving
endpoints. Set `allow_origin` in recipe defaults to one exact origin or a list
of exact `http://`/`https://` origins; the plugin validates them and renders
repeated `--allow-origin` flags on rank-0 Flare only. There is no default
allowlist: API clients that send no `Origin` header are unaffected, while
browser or WebSocket clients need their exact origin listed. The
`flare-glp-proxy` forwards the client `Origin` header, so allowlisting happens
on Flare behind the proxy.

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
