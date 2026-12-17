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
