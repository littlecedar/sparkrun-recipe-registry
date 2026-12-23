# `vllm-mimo-content-probe`

Rank-0 `pre_exec` hook for the MiMo-V2.6-Flash-RL NVFP4 TP=2 arm. It waits for
the live vLLM serve and records what the model actually generates, because the
readiness check alone cannot tell a healthy serve from one that loops a single
token.

## Why this exists

Three support boots of
`recipes/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml` reported
`boot_verdict: healthy` while every prompt decoded the constant token `lock`
to the token limit. sparkrun's readiness probe sends one chat request with
`max_tokens: 1`, and the watchdog only checks the HTTP status, so one
arbitrary token is indistinguishable from a correct reply. A boot whose only
inference request is that probe records no `content`, `completion_tokens` or
`finish_reason` and therefore cannot show the defect is fixed.

## What it does

The hook detaches the probe with `setsid`/`nohup` on the head node and returns
before the engine starts; `probe.py` then polls `/v1/models` and records:

| surface | request | acceptance |
|---|---|---|
| `/v1/completions` (twice) | `The capital of France is`, temperature 0, max_tokens 64 | text contains `Paris`, `finish_reason: stop`, both runs byte-identical |
| `/v1/chat/completions` | `enable_thinking: false`, temperature 0, max_tokens 64 | non-empty `content` contains `Paris` |
| `/v1/chat/completions` | `enable_thinking: true`, temperature 0, max_tokens 512 | non-empty, non-collapsed `content` or `reasoning_content` |

A reply is a repetition collapse when it is empty or one short unit repeated
four or more times (`locklocklock…`); ordinary prose does not match. The
receipt is written to `/tmp/vllm-mimo-content-probe/receipt.json` even when a
probe fails, and stdout — including the final `VERDICT PASS|FAIL` and the
receipt JSON — is appended to `/tmp/sparkrun_serve.log` for the support boot
harvest. The hook always exits 0: a failed probe is evidence, not a launch
error.

## Manual use

On the head node, against the live serve:

```bash
recipes/explore/mods/vllm-mimo-content-probe/run.sh \
    --base-url http://127.0.0.1:8000 \
    --outdir ~/probes/mimo-content
```

`probe.py --selftest` exercises the collapse detector and the verdict mapping
with no network and no serve.

## Env

| variable | default |
|---|---|
| `MIMO_PROBE_URL` | `http://127.0.0.1:8000` |
| `MIMO_PROBE_OUTDIR` | `/tmp/vllm-mimo-content-probe` |
| `MIMO_PROBE_WAIT_S` | `3600` |
| `MIMO_PROBE_REQUEST_TIMEOUT_S` | `600` |
