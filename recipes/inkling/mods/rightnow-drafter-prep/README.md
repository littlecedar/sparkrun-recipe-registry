# rightnow-drafter-prep

Build the prepared DFlash2 drafter that RightNow Mini's engine serves, into the
persistent runtime cache, before vLLM starts.

## Why it exists

`incoai/Inkling-2-Mini-DFlash2` is a block drafter published for Inkling 2 Mini,
but on a stock vLLM it proposes few tokens the model accepts. RightNow AI's
engine (`RightNowAI/RightNow-Mini`, Apache-2.0) removes three mismatches without
touching the engine or training anything: it writes the base model's normalized
embedding table into the drafter weights, sets the engine's layer list from the
drafter's own config, and switches off the logit cap the drafter was trained
with after correction. Measured by RightNow on one GPU, same weights and same
64-prompt client: **729.6 t/s one stream with the preparation, 650.3 without,
257.7 with no drafting**.

`build_drafter.py` is that script, vendored verbatim from
`RightNowAI/RightNow-Mini@7c3bd43e` `engine/build_drafter.py` (Apache-2.0; the
repo's `LICENSE` and `NOTICE` apply). The mod is what runs it at `pre_exec`.

## What it does

- Resolves the two staged snapshots from the HF cache mount by their pinned
  revisions — base `thinkingmachines/Inkling-2-Mini@c9d02830`, drafter
  `incoai/Inkling-2-Mini-DFlash2@4f9088ea` — and **fails closed** if either is
  missing or holds no weights (`config.json` plus at least one
  `*.safetensors`): a launch that silently served the unprepared drafter would
  report a different engine than the recipe names, and a config-only snapshot
  cannot be prepared at all. `c9d02830` is the pool's revision and the one the
  boot receipt used; RightNow's `fcd43a42` differs from it only in `README.md`,
  so either blob set prepares identically (`MOD_MODEL_REV` covers a launch that
  stages the other).
- Runs the vendored script, writing `model.safetensors` (~1.9 GB: the 990 MB
  drafter plus the 926 MB embedding table) and the rewritten `config.json` into
  `/cache/runtime/rightnow-mini/drafter-<drafter-revision>`.
- **Publishes atomically.** The build goes into a sibling
  `drafter-<revision>.tmp.<pid>` on the same filesystem and is renamed onto the
  final path only after verification, so a path vLLM opens is never
  half-written.
- **Publishes one checkpoint, not a merged repo copy.** The vendored script
  copies every non-`.safetensors`, non-`config` file from the drafter snapshot,
  which includes that snapshot's shard index; the mod deletes
  `model*.safetensors.index.json` from the build, requires exactly one
  `model.safetensors`, and rejects a truncated or header-only file.
- **Reuses only a self-verifying directory.** `$OUT/.complete` is written last
  and records both revisions, the weight file's byte size and `written_at`; a
  directory is reused only when that sentinel parses, its
  `drafter_revision`/`model_revision` equal the pinned revisions and its
  `bytes` equals `stat -c %s model.safetensors`. Anything else — config-only,
  weights-only, a stale revision, a size mismatch — is removed and rebuilt, so
  the cost is still paid once per node and a drafter re-pin rebuilds instead of
  reusing a stale preparation.
- **Says what it did in the launch log.** The mod's output goes both to
  `remote-stage/launch.log` and `/cache/runtime/modlogs/rightnow-drafter-prep.log`
  (no `exec >>`, which used to hide it). Each run logs `stat` for the runtime
  cache root, `findmnt -T` for its mount source, the existing directory listing,
  the reuse/rebuild decision with its reason, and the published
  `model.safetensors` inode and size — the evidence needed to tell a rebuild
  from a host/container mount mismatch if an `ENOENT` ever recurs.
- Knobs: `MOD_MODEL_REV`, `MOD_DRAFTER_REV`, `MOD_PREPARED`, `MOD_HUB`,
  `MOD_CACHEDIR`, `MOD_LOGDIR`. Log at
  `/cache/runtime/modlogs/rightnow-drafter-prep.log`. Guarded by
  `tests/test_rightnow_drafter_prep_mod.py`.

The recipe must point `speculative_config.model` at the same
`/cache/runtime/rightnow-mini/drafter-<revision>` path; that path is not an HF
repo id, which is why the recipe stages the drafter through
`distribution_config.additional_models` and writes the speculative config
inline instead of letting the vLLM runtime detect it.
