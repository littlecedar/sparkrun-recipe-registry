# Lumine2 — pinned snapshot

Model: `LumineResearch/Lumine2` @ `64536d015fde3c5b519b05b314ada4c64beb646f`

This is the runbook for the head-side fetch that clears `asset_acquisition` gate
`gate-d98ebce2d0e2`. It is a pending acquisition: no recipe exists yet (the source
pre_production item owns the arm), and nothing here claims the snapshot is present.

## Fetch

Run on the head, unchanged:

```sh
HF_HUB_CACHE=/mnt/beegfs/huggingface/hub \
  hf download LumineResearch/Lumine2 \
  --revision 64536d015fde3c5b519b05b314ada4c64beb646f
```

Never substitute `HF_HOME` or `~/.cache`, a tag, `main`, a short revision, or
`--local-dir`: only the 40-character pin names the snapshot at
`/mnt/beegfs/huggingface/hub/models--LumineResearch--Lumine2/snapshots/64536d015fde3c5b519b05b314ada4c64beb646f`.

## Required contents

Under
`models--LumineResearch--Lumine2/snapshots/64536d015fde3c5b519b05b314ada4c64beb646f`,
the revision has **18 files** totaling **19,328,692,970 B** (18.00 GiB):

- `config.json` (2,855 B), `chat_template.jinja`, `tokenizer.json`,
  `tokenizer_config.json`;
- vision preprocessing: `preprocessor_config.json`, `processor_config.json`;
- `model.safetensors.index.json` (70,357 B) and all 4 `model*.safetensors` shards
  (`model-00001-of-00004.safetensors` through `model-00004-of-00004.safetensors`),
  summing to **19,306,303,864 B** (17.98 GiB);
- repository metadata and card: `.gitattributes`, `README.md`, `README_zh.md`, and
  the four `assets/*.jpg` images.

There is no `generation_config.json` in this revision. The architecture is
`Qwen3_5ForConditionalGeneration` (`model_type: qwen3_5`, `transformers_version:
5.14.1`) with no `auto_map`: no architecture modules are bundled in the repo, so no
`*.py` files are expected. Every snapshot symlink must resolve to a complete blob.

## Verification

- Summed `stat -Lc %s` over all 18 snapshot files equals **19,328,692,970 B**, and the
  four `*.safetensors` shards equal **19,306,303,864 B**.
- No `*.incomplete` blobs remain under
  `/mnt/beegfs/huggingface/hub/models--LumineResearch--Lumine2`.
- A second identical `hf download` exits 0 and fetches nothing.

Record the observed file count, shard count, and byte totals here after the fetch.

## Failure handling

A 401/403 or restricted/gated-license line means stop and record the first error line
verbatim: that is an `external_access` boundary, not retry work. The revision answers
an anonymous metadata request with `gated: false` and `private: false`, so this is
unexpected.

## Provenance

Revision metadata
(`/api/models/LumineResearch/Lumine2/revision/64536d015fde3c5b519b05b314ada4c64beb646f?blobs=true`,
read 2026-12-17): `gated: false`, 18 files, 4 shards, 19,328,692,970 B, license
`apache-2.0` per `cardData`.

## Assessment outcome — retired 2026-12-17

**Retired from the explore lane.** The arm was never present under `recipes/explore/` at `main`
HEAD; the recipe is archived at
[`attic/explore/lumine2-9.65b-bf16-vision-tools-vllm.yaml`](../../attic/explore/lumine2-9.65b-bf16-vision-tools-vllm.yaml)
preserving revision `64536d015fde3c5b519b05b314ada4c64beb646f` and Apache-2.0 provenance, and is
listed in [`attic/explore/ARMS-MANIFEST.md`](../../attic/explore/ARMS-MANIFEST.md).

- **Failure:** llama-benchy v0.4.0's hard coherence gate fails at the first cell (d0 c1) with
  `Coherence test FAILED: Expected 'Paris'. Got: The capital of France反过来...`, leaving
  `throughput.cells` empty.
- **Signature:** `perf:healthy:clean` across four healthy boots (boot verdict healthy, OOM clean,
  TTR ~260 s, quality battery mostly passing).
- **Deterministic, non-transient, not an engine fault:** the checkpoint's `chat_template.jinja` is an
  explicit BC template with no implicit thinking prefix — it adds a think marker only when
  `enable_thinking` is truthy, and the config sets no default — so the mixed-language answer is the
  model's direct content, not an unparsed reasoning channel. A reasoning parser or
  `enable_thinking: false` would not change it, and llama-benchy grades `content` + `reasoning` +
  `reasoning_content` anyway.
- **Decision:** no recipe knob changes this checkpoint's answer to the probe, and retrying the same
  `perf:healthy:clean` signature is refused. The arm is retired rather than re-booted or bounced to
  the owner; the `ornith` 122B incoherence triage is the lane precedent. Receipt `run-fd509c81bcb8`
  (source item `item-99b0aca74d73`).
