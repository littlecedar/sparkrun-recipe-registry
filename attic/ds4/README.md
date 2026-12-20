# Archived DeepSeek V4.1-Flash material (`attic/ds4/`)

This directory holds **archived, not-for-production** DeepSeek V4.1-Flash
material for the `ds4` model family: the retired EXL3/vLLM lane and its
documentation. It was moved out of `recipes/ds4/` when the SGLang knapcio
recipe was chosen for go-live.

## Why it is archived

- **Superseded for go-live.** The shipped recipe is
  `recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml` (SGLang, TP=4,
  1M context). It serves the official `deepseek-ai/DeepSeek-V4.1-Flash`
  checkpoint and is faster single-stream than the EXL3 arms here
  (`README.md` records 46.5 t/s C1 against 40.7 for the EXL3 TP=4 1M
  arm).
- **Kept as load-bearing reference.** The material here is cited by the shipped
  lane and by later work: the measured per-topology numbers, the negative
  results (TP=2 closed, the retired `instanttensor` load path, the `drop-caches`
  and cache-flusher non-findings), the residency / memory analysis of the 203 GB
  Engram, and the DSpark draft-depth (k) sweep.
- **The move is reversible.** Everything was relocated with `git mv` / `git
  rename`; history is intact, so any file can be restored (see below).

## Contents

- [Why it is archived](#why-it-is-archived)
- [Status](#status)
- [Restoring a file](#restoring-a-file)

## Status

- **2026-11-18:** 14 `zz-` arms retired here — the picom probe and its three
  `zz-ds4-1017-picom-*` variants, the EXL3 TensorFold TP=4 arm, the seven SM121 survey arms, and
  the template A/B and malloc-pin A/B. Each had booted or been refused on record before it moved;
  the lane's `README.md` attic index carries each one's receipt.
- Nothing here is wired into `recipes/` any more.
- These recipes are **not validated and not shipped from here**; the registry
  ships the SGLang knapcio recipe only.
- The ds4 guard suite, `tests/test_ds4_recipes.py`, still covers these files as
  frozen regression coverage: its EXL3-lane, picom, marlin and pin constants resolve under this
  directory (`ATTIC_DIR`), and the suite passes against them. Restoring a file
  above means editing those constants back to `recipes/ds4/`.

## Declined updates

### Update finding `11a463c840f1` — `IndrasMirror/DeepSeek-V4.1-Flash-1214-XQ-EXL3-Uncensored` (declined 2026-12-20)

The `D:newer-quantisation` finding proposes repinning
`recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` to
`IndrasMirror/DeepSeek-V4.1-Flash-1214-XQ-EXL3-Uncensored`. It is **not
adopted**:

| item | evidence |
|---|---|
| shipped arm | the recipe is a `flare-glp` arm serving the pinned `littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless@94496e4adea3256a4b9f873fb67c5539b202fe20` core with baked GLP steering (`msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40@6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2`) and dual served aliases. |
| runtime cache leaf | top-level `model: deepseek-ai/DeepSeek-V4.1-Flash-1214` plus `model_revision: 1589ebaad349c28fa53ee02584ff0b48c1728522` intentionally select sparkrun's `/cache/runtime` leaf; repinning would move it and orphan trust/plugin state. |
| checkpoint format | the proposal is an EXL3 GGUF pack that the `flare-glp` runtime cannot load; adopting it would replace the prepared Flare core and drop the baked GLP directions and dual served aliases. |
| revision pin | the finding carries no resolved 40-character `model_revision`. |

`recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml` is
unchanged. An archival tombstone at
[`attic/ds4/zz-declined-indrasmirror-deepseek-v4.1-flash-1214-xq-exl3-uncensored.yaml`](zz-declined-indrasmirror-deepseek-v4.1-flash-1214-xq-exl3-uncensored.yaml)
records the declined repo so the update census skips it; it is not a runnable
arm and must not be booted.

## Restoring a file

```bash
git mv attic/ds4/<file> recipes/ds4/<file>
```

The move is recorded in history; use `git log --follow -- attic/ds4/<file>` (or
`git log --diff-filter=R`) to find the rename and its prior path.
The gate reads this lane as frozen provenance: an edit here selects no test
bundle, and the merge queue is what re-gates the combined tree.
