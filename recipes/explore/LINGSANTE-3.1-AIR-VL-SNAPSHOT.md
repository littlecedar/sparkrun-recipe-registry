# LingSante-3.1-air-VL 64B MXFP4 — pinned snapshot

Model: `inclusionAI/LingSante-3.1-air-VL-MXFP4` @ `be6dd27338cdb9677e11418ec62b349dfb48fb2d`

This is the runbook for the head-side fetch that clears `asset_acquisition` gate
`gate-20e9fc3e1521`. The recipe is
`recipes/explore/lingsante-3.1-air-vl-mxfp4-tp1-sglang.yaml`; this is still a
pending acquisition, and nothing here claims the snapshot is present.

## Fetch

Run on the head, unchanged:

```sh
HF_HUB_CACHE=/mnt/beegfs/huggingface/hub \
  hf download inclusionAI/LingSante-3.1-air-VL-MXFP4 \
  --revision be6dd27338cdb9677e11418ec62b349dfb48fb2d
```

Never substitute `HF_HOME` or `~/.cache`, a tag, `main`, a short revision, or
`--local-dir`: only the 40-character pin names the snapshot at
`/mnt/beegfs/huggingface/hub/models--inclusionAI--LingSante-3.1-air-VL-MXFP4/snapshots/be6dd27338cdb9677e11418ec62b349dfb48fb2d`.

## Required contents

Under
`models--inclusionAI--LingSante-3.1-air-VL-MXFP4/snapshots/be6dd27338cdb9677e11418ec62b349dfb48fb2d`,
the revision has **68 files** totaling **69,599,409,110 B** (64.82 GiB):

- 50 shards: `model-00001-of-00050.safetensors` through
  `model-00050-of-00050.safetensors`, summing to **69,578,795,992 B** (64.80 GiB);
- `config.json` (4,351 B), `generation_config.json` (178 B),
  `model.safetensors.index.json` (11,913,857 B), `chat_template.jinja`,
  `tokenizer.json`, `tokenizer_config.json`, `special_tokens_map.json`;
- vision preprocessing: `preprocessor_config.json`, `processor_config.json`,
  `image_processing_bailingmm2.py`, `processing_bailingmm2.py`;
- bundled `custom_code` modules named in `config.json` `auto_map` and the model
  package: `configuration_bailing_moe_v3_vl.py`, `modeling_bailing_moe_v3_vl.py`,
  `bailingmm_utils.py`, `bailingmm_utils_video.py`;
- repository metadata and card: `.gitattributes`, `README.md`,
  `assets/benchmark-overview.png`.

The architecture is `BailingMoeV3VLForConditionalGeneration`
(`model_type: bailing_moe_v3_vl`) with `auto_map` entries resolving to the bundled
`configuration_bailing_moe_v3_vl.py` and `modeling_bailing_moe_v3_vl.py`. Every
snapshot symlink must resolve to a complete blob.

## Verification

- All 68 snapshot files are present, including all 50
  `model-*-of-00050.safetensors` shards and the 18 non-shard files.
- Summed `stat -Lc %s` over the snapshot equals **69,599,409,110 B**, of which the
  50 shards equal **69,578,795,992 B** and the 18 non-shard files equal
  **20,613,118 B**.
- Every snapshot symlink resolves to a complete blob and no `*.incomplete` blobs
  remain under
  `/mnt/beegfs/huggingface/hub/models--inclusionAI--LingSante-3.1-air-VL-MXFP4`.
- A second identical `hf download` exits 0 and fetches nothing.

Record the observed file count, shard count, and byte totals here after the fetch.

## Failure handling

A 401/403 or restricted/gated-license line means stop and record the first error line
verbatim: that is an `external_access` boundary, not retry work. The revision answers
an anonymous metadata request with `gated: false` and `private: false`, so this is
unexpected.

## Provenance

Revision metadata
(`/api/models/inclusionAI/LingSante-3.1-air-VL-MXFP4/revision/be6dd27338cdb9677e11418ec62b349dfb48fb2d?blobs=true`,
read 2026-12-18): `gated: false`, `private: false`, 68 files, 50 shards,
69,599,409,110 B; license `mit` per `cardData`.
