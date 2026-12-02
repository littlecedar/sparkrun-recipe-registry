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
  missing: a launch that silently served the unprepared drafter would report a
  different engine than the recipe names. `c9d02830` is the pool's revision and
  the one the boot receipt used; RightNow's `fcd43a42` differs from it only in
  `README.md`, so either blob set prepares identically (`MOD_MODEL_REV` covers a
  launch that stages the other).
- Runs the vendored script, writing `model.safetensors` (~1.9 GB: the 990 MB
  drafter plus the 926 MB embedding table) and the rewritten `config.json` into
  `/cache/runtime/rightnow-mini/drafter-<drafter-revision>`.
- Skips when the output already exists, so the cost is paid once per node; the
  revision in the path means a drafter re-pin rebuilds instead of reusing a
  stale preparation.
- Knobs: `MOD_MODEL_REV`, `MOD_DRAFTER_REV`, `MOD_PREPARED`, `MOD_HUB`,
  `MOD_LOGDIR`. Log at `/cache/runtime/modlogs/rightnow-drafter-prep.log`.

The recipe must point `speculative_config.model` at the same
`/cache/runtime/rightnow-mini/drafter-<revision>` path; that path is not an HF
repo id, which is why the recipe stages the drafter through
`distribution_config.additional_models` and writes the speculative config
inline instead of letting the vLLM runtime detect it.
