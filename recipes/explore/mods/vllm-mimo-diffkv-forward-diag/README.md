# vllm-mimo-diffkv-forward-diag

Read-only instrumentation for the open zero-attention defect in
`recipes/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml`.

Three receipts show finite qkv activations next to `attn` output of exactly
`0.0` at every traced layer, with no NaN/inf, so greedy decoding emits the
constant token `lock` to the token limit. The empty-segment guard, the
KV-cache-layout reading, a backend override and an engine repin were each
disproved against the pinned engine (`0.35.0rc1.dev499+gf07ca0633`), so this
mod deliberately changes no kernel arithmetic.

## What it logs

`run.sh` patches `vllm/v1/attention/backends/triton_attn_diffkv.py` so
`TritonAttentionDiffKVImpl.forward` prints one line per probed call:

```
vllm-diffkv-diag kind=live layer=... num_actual=... query_rows=... seqs=...
  max_query_len=... sliding=... has_sinks=... cache_shape=... cache_stride=...
  cache_absmax=... v_absmax=... q_absmax=... out_pre=...
vllm-diffkv-diag exit out_post=...
```

- `kind=none` means `attn_metadata is None`, the path that returns
  `output.fill_(0)` before any kernel runs.
- `num_actual` vs `query_rows` catches a metadata build that trims every token.
- `cache_shape`/`cache_stride` plus `v_absmax` (same `transpose(1, 2)` and V
  slice the impl uses) show whether V lands where the kernel reads it.
- `out_pre`/`out_post` show whether the impl writes anything at all.

The probe stops after two live calls per layer and 16 distinct layers, so a
long decode does not flood the node log. Lines go to the serving process's
stdout, which the support boot harvest captures in
`serve-live-*-node_*.log`.

## Contract

- Anchors are exact and must match once; a rewritten upstream forward fails the
  launch instead of running uninstrumented.
- Idempotent through the `sparkrun: DiffKV forward diagnostic` marker.
- No tensor math is changed; drop the mod once the cause is fixed.
