# mods/

Shared `sparkrun` mods — pre-launch container hooks that patch or stage files inside the serving
image before the engine execs. A mod belongs here only when recipes in **two or more lanes** use it
(`mod-template/` is the exception: a scaffold no recipe references). A mod relevant to a single lane
lives at `recipes/<lane>/mods/<mod>/` and must be referenced **unscoped** as `mods/<name>` — sparkrun
resolves it adjacent to the recipe (`sparkrun/core/mods.py` rule 2), and `@littlecedar/mods/<name>` is
broken there. The shared set is asserted by `tests/test_mods_lane_locality.py`.

`mod-template/run.sh` is the **authoritative harness**: there is no shared library (sparkrun ships only
the mod's own directory, so a `mods/common.sh` would not exist at launch), so a new mod copies the
template. It carries the SPDX header (`AGPL-3.0-or-later`), `set -euo pipefail`, the
`MOD_NAME`/`MOD_DESCRIPTION`/`MOD_MAINTAINER` exports, `reown()` (mods run as root; the runtime-cache
mount owner is inferred from `stat`), `log`/`log_var`/`log_cmd`, and log rotation under
`/cache/runtime/modlogs`.

| mod | what it does | mounted by |
|---|---|---|
| `mod-template` | Authoritative hand-copy mod harness; not a runnable mod | no shipped recipe |
| `drop-caches` | Fail-closed HOST page-cache drop from a privileged mod | no shipped recipe (four lanes list eugr's inert copy) |
| `pip-install-fastsafetensors` | `pip install fastsafetensors` into the image | cybersec (4), ornith (2), qwen3 (1) |
| `flare-glp-launcher` | Stage Flare runtime directories, launch metadata, and optional API key | ds4 (2), mistral (2), muse (2) |
| `glp-vector-stage` | Stage and verify the pinned GLP steering vector | ds4 (4), mistral (2), muse (2) |

## Contents

- [mod-template](#mod-template)
- [drop-caches](#drop-caches)
- [pip-install-fastsafetensors](#pip-install-fastsafetensors)
- [flare-glp-launcher](#flare-glp-launcher)
- [glp-vector-stage](#glp-vector-stage)
- [Authoring mechanics and failure modes](#authoring-mechanics-and-failure-modes)
- [Unmounted mods](#unmounted-mods)

## mod-template

Not a CLI and not a runnable mod — a **scaffold**: copy `mod-template/run.sh` as the starting point for
any new mod. It ships the house harness (metadata exports, logging/rotation, `reown()`, `log_var`,
`log_cmd`, the config block, and a "main mod scripting zone"), and is the file every guard in `tests/`
checks other mods against for those harness bits. `mod-template` is exempt from the shared-only rule
because it is a scaffold, not something a recipe references.

## drop-caches

Drops the **host** kernel page cache from a privileged mod — and **refuses to pretend** when it cannot.
It reads `Cached:` from `/proc/meminfo`, `sync`s, writes `MOD_DROP_CACHES_LEVEL` (default `3`) to
`/proc/sys/vm/drop_caches` with a **single** stdout redirect, re-reads `Cached:`, and `die`s (exit 1) if
the write fails. It exists because `@eugr/mods/drop-caches`, which four lanes list, is **inert** for two
independent reasons reproduced 2026-09-27: sparkrun's default rootless launch mounts `/proc/sys` `ro`
(so the write is refused), and eugr's command has a redirection-order bug (`echo 3 > …drop_caches >>
log 2>&1` sends `3` to the log, not the target). This copy fixes both and fails closed.

**Caveat — rootful launch required.** `privileged` is trust-gated (`core/launcher.py:_TRUST_GATED_EXECUTOR_KEYS`),
so a cache drop only happens on a `--rootful` launch (or `-o privileged=true`) of a trusted recipe;
under the default rootless launch this mod correctly **fails the launch**. `/proc/sys` is not
namespaced, so the drop is **whole-node**, not per-container — it evicts every tenant's warm cache.
`MOD_DROP_CACHES_MODE` is `once` (default) or `loop` (eugr parity; prefer `once`). Knobs:
`MOD_DROP_CACHES_MODE`/`_INTERVAL`/`_LEVEL`/`_TARGET` (the last a test hook). Guarded by
`tests/test_drop_caches_mod.py`, which runs it against a stand-in target to prove both the writable
(`rc 0`, level written) and unwritable (`rc 1`, no silent success) paths.

## pip-install-fastsafetensors

`pip install --force --break-system-packages fastsafetensors` into the serving image, then `reown`s the
runtime cache. Mounted by the sglang lanes that load weights through the fastsafetensors reader
(cybersec, ornith, qwen3).

**Caveat — it only does anything with `load_format: fastsafetensors`.** The qwen4 labquant recipe
deliberately omits it because it runs `load_format: safetensors` — and worse, the two fastsafetensors
mods exec as root and leave a root-owned `flashinfer_jit.log` in the persisted per-model runtime cache,
making the first launch of a new model key die as uid 1000 with a sticky `PermissionError`; re-add them
only if you set `load_format=fastsafetensors`. The `reown` in this mod, and the TP=2 hard-memory case
(`load_format=fastsafetensors` retains ~26.9 GB more device memory than `safetensors`, tipping
`--mem-fraction-static 0.85` past the KV-pool fit), were handled by the shared
`fix-fastsafetensors-tp2-sglang` (retired to `attic/cybersec/mods/fix-fastsafetensors-tp2-sglang` on
2026-12-21; no shipped recipe mounts it) — which had to be listed **after** this one, since mods
resolve into sequential `pre_exec` entries.

## flare-glp-launcher

Stages the persistent container filesystem for the `flare-glp` runtime plugin:
it verifies `/cache/runtime` is Sparkrun's runtime-cache bind mount, creates
`/cache/runtime/flare/{cores,logs,run,trust,prefix-cache}`, generates the shared
`0600` API key when `FLARE_AUTH=1`, and reowns the tree to the runtime-cache
owner. Used by the ds4, mistral and muse GLP weightless arms. Full contract and the
structured recipe-default table: [`flare-glp-launcher/README.md`](flare-glp-launcher/README.md).

## glp-vector-stage

Stages and verifies the GLP steering vector on every node: it resolves the GGUF
in the configured Hugging Face cache from the recipe's `GLP_REPO`,
`GLP_REVISION`, `GLP_FILE`, and `GLP_SHA256`, fails closed on a missing or
mismatched file, copies it atomically to `/cache/runtime/glp/vector.gguf`, and
logs the digest and size. It never downloads. Used by the ds4, mistral and muse
weightless arms; recipe env pins select the DeepSeek-V4.1, NemoChonk-Nano or
Muse-Glimmer vector. Full contract: [`glp-vector-stage/README.md`](glp-vector-stage/README.md).

## Authoring mechanics and failure modes

- **Execution model.** Mods run as `pre_exec` in every container, sequentially, fail-fast; a
  non-zero exit tears the whole launch down, so a patch must be idempotent and is re-applied on
  every launch (fresh container).
- **Root and ownership.** Mods run as root and cannot learn the real uid from the environment.
  Infer ownership from a known path (`stat -c '%u' /cache/runtime`) and `reown()` anything
  created under `/cache/runtime`, or downstream user processes fail on root-owned leftovers.
  Idempotence is content-based, not timestamp-based; writes are `tmp` + `os.replace` restoring
  owner/mode.
- **Never import the inference engine (or any JIT-heavy library) from a `pre_exec` hook** — the
  highest-cost trap here. `import sglang` triggers flashinfer JIT, which writes root-owned build
  artifacts under `/cache/runtime`; the uid-1000 server then dies at launch with
  `PermissionError`, and **every later launch of that recipe fails identically** because the
  poisoning persists. Recovery needs `sudo chown -R 1000:1000 <runtime-cache dir>`. `torch` +
  `safetensors` are safe for byte-level checkpoint rewriting; if an import is unavoidable,
  `chown -R` the **whole** runtime-cache mount (reowning only your subdirectory misses the JIT
  cache).
- **Three ways a `pre_exec` mod passes dry-run and dies on the cluster:** a `python3 - <<'PY'`
  heredoc has its own scope, so the bash `warn`/`die` helpers are invisible (`NameError`); `find`
  on a nonexistent directory aborts the whole mod under `set -euo pipefail` (`mkdir -p` first and
  comment it as load-bearing); and a **self-deleting** config-file workaround splits the group,
  because `pre_exec` runs once **per node** against one shared host-mounted dir — the first node
  gets the override and every later node the default, surfacing as a numerical mystery.
- **Hook deadline.** A `pre_exec` hook is bounded by `hooks.timeout_s` (default 3600 s) or the
  entry's own `timeout:` (`timeout: 0` = unbounded); 0.4.2's hardcoded 600 s cap was removed
  upstream (`orchestration/hooks.py:181-187`, issue #326). A mod's own `MOD_TIMEOUT` cannot
  extend it. A fetch or pack that can outlive the hook must detach (`setsid nohup`) and be
  resumable.
- **Verify the artifact, not the log or exit status.** A pidfile or a started loop reads as
  success while the actual write never happened; verify the effect from the artifact the mod
  wrote in the runtime cache.
- **Fail closed, and assert numeric contracts:** unknown state → `die`; refuse to patch when
  anchors are missing rather than guessing. A vendored patcher must prove its anchor
  byte-matches the **real** file extracted from the image (`--check` → compatible → apply →
  `--check` → already patched), md5 the file, and back the target up once. Read a vendored mod's
  README for its **own no-op condition** before claiming it helps.
- **A mod that looks alive can be doing nothing** (the `drop-caches` lesson: rootless `/proc/sys`
  is read-only, and left-to-right shell redirects sent the `3` to the log). Cache hygiene belongs
  at point of use as `posix_fadvise(DONTNEED)`, not as a node-wide drop.
- **Resolution order.** An unscoped mod reference resolves against the recipe's own directory,
  not the repo root (the run-from directory's `mods` symlink participates, so repo-root `mods/`
  is reachable that way). The registry-scoped `@registry/mods/name` form resolves **only** from
  the node's registry git clone, so an uncommitted or unpushed mod is invisible. Order: write mod
  → `git add <dir> && git commit` → `registry update <registry>` → re-render.

## Unmounted mods

Three live mods in this registry are mounted by **no shipped recipe**, plus archived provenance copies
(their dispositions are recorded here so they are not lost to grep).

- **`drop-caches` (top-level, shared).** The fail-closed replacement for `@eugr/mods/drop-caches`. No
  shipped recipe mounts it — four lanes (qwen4, ds4, qwen3, ornith) list eugr's inert copy — but it stays
  in the shared set **by design** as the fixed counterpart of a mod those lanes name. See
  `mods/drop-caches/README.md`; the exception is recorded in root `AGENTS.md` and
  `tests/test_mods_lane_locality.py`.

- **`dsv41-engram-fetch`** (`recipes/cybersec/mods/dsv41-engram-fetch`). Pre-launch Engram-table fetch
  wrapping the live `tools/build-dsv41-engram.py`; unmounted since 2026-10-17, the shipped TensorFold
  TP=2 arm reads node-local Engram tables or the launcher's `--stock-model` pack, so this remains the
  out-of-band pre-warm path. Guarded by `tests/test_dsv41_engram_builder.py`, and
  `tests/test_cybersec_recipes.py` asserts it is not mounted. Source:
  `recipes/cybersec/mods/dsv41-engram-fetch/README.md`.

- **`fix-sglang-radix-chunked-insert`** (`recipes/qwen4/mods/fix-sglang-radix-chunked-insert`). Defers
  chunked-prefill radix-cache inserts to request completion, stopping the hybrid (Mamba/GDN) radix cache
  from referencing KV pages a retraction has freed — the corruption behind sglang#38319's `!!!!` decode
  loop. All four source anchors were re-verified against the pinned image, but it is **not mounted by any
  shipped recipe**. Disposition: a **correctness/quality fix, not a performance one** — deferring inserts
  gives up some prefix reuse within a long chunked prefill, so expect no tok/s change and treat any as
  noise; its value is removing a class of silent wrong-output failures. It is a **port of third-party
  code** (Apache-2.0 headers retained). Source:
  `recipes/qwen4/mods/fix-sglang-radix-chunked-insert/README.md`; `attic/qwen4/AGENTS.md` (records the
  stream as closed with anchors re-verified).

- **`vllm-mimo-diffkv-forward-diag`** (`attic/explore/mods/vllm-mimo-diffkv-forward-diag`). Read-only
  instrumentation for the open zero-attention defect on the MiMo-V2.6-Flash-RL trial:
  patches `TritonAttentionDiffKVImpl.forward` to log bounded activation evidence and changes no kernel
  arithmetic. **Archived 2026-12-22** with its only recipe user (`attic/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml`),
  together with the trial's other three lane-local mods (`attic/explore/mods/vllm-fused-qkv-per-shard-scale/`,
  `vllm-mimo-diffkv-segment-guard/`, `vllm-mimo-content-probe/`). Source:
  `attic/explore/mods/vllm-mimo-diffkv-forward-diag/README.md`;
  `attic/explore/ARMS-MANIFEST.md`.

- **`skip-labquant-vision-tower`** (`attic/qwen4/mods/skip-labquant-vision-tower`). Set
  `language_model_only: true` in the patched `config.json` so SGLang can load the old labquant export
  whose vision tower was MXFP8-quantised (the scales had no destination under `quant_config=None`).
  **Dropped as obsolete** on the current step-5500 labquant revision: that revision ships the vision
  tower **BF16** and already lists `model.visual.*` in `quantization_config.ignore`, so the load failure
  is gone and the export **serves vision again** — the mod is now deliberately absent from the shipped
  recipe and archived with the arms under `attic/qwen4/arms/` that name it. Source: `attic/qwen4/AGENTS.md`
  (mods chain) and `recipes/qwen4/README.md`.

- **`dsv41-vision-overlay`** — **SHIPPED 2026-10-15, now archived as provenance.** The experimental
  trial that gave the TensorFold DSV41 TP=2 lane image input was folded into
  `recipes/ds4/mods/tensorfold-dsv41-launcher`: the launcher passes `--vision` (opt-in) and ships the 43
  `*.ffn.gate.bias_vl` routing-bias tensors the EXL3 checkpoint omits, failing closed if
  `vl_bias.safetensors` is missing. The trial copy — which demonstrated the mechanism (verified
  2026-10-06: `VL bias for 43 gates`, three discriminating images read correctly) — now lives at
  `attic/ds4/mods/dsv41-vision-overlay/` and mounts nothing. Source:
  `attic/ds4/mods/dsv41-vision-overlay/README.md`; `attic/ds4/AGENTS.md` §12.14.