# `tensorfold-dsv41-launcher`

Lane-local pre-launch mod for the ds4 lane's TensorFold DeepSeek-V4.1-Flash TP=2 shim
(`recipes/ds4/deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml`). It was shared with the
cybersec abliterated TP=2 arm until that arm retired to `attic/cybersec/` on 2026-12-21, so
the lane moved it beside the recipe per the shared-only `mods/` rule.

Reference it unscoped as `mods/tensorfold-dsv41-launcher`; sparkrun resolves it adjacent to
the recipe (rule 2 of its mod resolution order), so `@littlecedar/mods/tensorfold-dsv41-launcher`
is no longer valid.

## What it does

The mod is a **fail-closed gate**: it asserts the `tensorfold` binary is on `PATH`,
`launcher.py` and `/cache/huggingface/hub` exist, and exits 1 if any is missing; it then creates
and re-owns the managed runtime-cache directories the launcher writes (`rank-cache/`,
`torch-extensions/`) and reports the Engram shard state. It modifies no image file. The recipe's
command runs `launcher.py --boot`, which maps sparkrun's per-node rendezvous flags onto
`tensorfold serve`.

**Snapshot stub check.** `resolve_checkpoint` accepts a tree only when it holds a top-level
`*.safetensors` whose `stat` size — symlinks followed, so an xet body counts as its real bytes —
clears a 1 MiB floor; a `config.json`-only tree is a staged stub, and the launcher refuses it
(exit 2) naming the path, entry count and resolved bytes instead of letting the engine die inside
the model load. A repo id with no local tree is still handed on as the bare id, but now logs the
resolved value, `entries=0 bytes=0` at WARN. `tests/test_snapshot_stub_guard.py` guards both, with
a negative control.

**Opt-in `--serve-debug` (2026-11-07).** The engine has **no `--log-level` and no `--log-requests`**:
every flag `tensorfold serve` parses is defined in its own `src/tensorfold/cli_args.py`, checked at
both pinned refs (`d5d7bb38` 0.6.3, `3825f62` 0.6.6), so "raise the log level" is not a lever this
engine offers. Its speculation numbers come from two places instead: a per-request
`rounds=… accepted=X/Y` line that is printed unconditionally (`server/app.py`), and the DSpark
acceptance report gated by `TF_DS_CONF_LOG=1` — drafts verified and kept per draft depth and per
confidence tenth, on rank 0 every 200 rounds (`families/deepseek_v41/cuda/multi.py`). `launcher.py
--serve-debug acceptance` sets that env; the default `none` adds nothing, so the shipped serve line
stays byte-identical. It **fails closed** on three counts: argparse `choices` refuses an unknown
profile, the launcher refuses if the `tensorfold` package cannot be located, and — before setting
the env — it reads the installed engine's source for both `TF_DS_CONF_LOG` and the report string
`drafts kept by depth`, refusing the serve when either is absent, because an engine build without
them ignores the env silently and the boot would produce no numbers.

**Opt-in `--vision` (shipped 2026-10-15).** `launcher.py --vision` enables image input: the shim
appends `--vision` to `tensorfold serve` and points `TF_DS_VISION_EXTRA` at its own directory, where
it ships `vl_bias.safetensors` (the 43 `*.ffn.gate.bias_vl` tensors the EXL3 checkpoint omits;
`attach_vl_bias()` takes a folder, not a file). It **fails closed** if that file is absent — the
engine only warns and routes image tokens with the text bias, which would look like working vision.
The ds4 TP=2 recipe passes `--vision`. Evidence: `attic/ds4/AGENTS.md` §12.14.

**Caveat — Engram is out-of-band and never fails closed.** The tables are two ~95 GiB shards of the
*official* checkpoint, absent from the EXL3 repo. They travel **with** the combined repo
(`littlecedar/…-with-engram`, `<snapshot>/engram/`), which the launcher's resolver prefers; the mod
**reports** which of the two homes is populated — the combined repo or the legacy flat
`TENSORFOLD_ENGRAM_DIR` (default `/cache/huggingface/hub/dsv41-engram`) — and says `degraded` only
when neither is, because the engine loads without them, with a warning.

License: AGPL-3.0-or-later.
