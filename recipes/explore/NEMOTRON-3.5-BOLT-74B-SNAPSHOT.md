# Nemotron-3.5-Bolt-74B-A9B-24GB NVFP4 — pinned snapshot

Model: `nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB` @ `c6cc2e8ffa353403213d6b9b18aaf8eb684d705a`

This is the runbook for the head-side fetch that clears `asset_acquisition` gate
`gate-f182bd1fbd4c`. It is a pending acquisition: no recipe exists yet (the source
pre_production item owns the arm), and nothing here claims the snapshot is present.

## Fetch

Run on the head, unchanged, under the acquirer's 6 h ceiling:

```sh
HF_HUB_CACHE=/mnt/beegfs/huggingface/hub \
  hf download nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB \
  --revision c6cc2e8ffa353403213d6b9b18aaf8eb684d705a
```

Never substitute `HF_HOME` or `~/.cache`, a tag, `main`, or a short revision: only the
40-character pin names the snapshot. The head hub path is configured in
`autofactory/docs/OPERATIONS.md`; why a prepared snapshot has this shape is in
`recipes/MECHANICS.md` §Notes.

## Required contents

Under `models--nvidia--NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB/snapshots/c6cc2e8ffa353403213d6b9b18aaf8eb684d705a`:
`config.json`, `generation_config.json`, `model.safetensors.index.json`, all 90
`model*.safetensors` shards, `chat_template.jinja`, `tokenizer.json`,
`tokenizer_config.json`, and the architecture modules (`configuration_nemotron_h*.py`,
`configuration_radio.py`), with every symlink resolving to a complete blob.

## Verification

- Summed `stat -Lc %s` over `*.safetensors` equals **24,083,745,496 B** (22.43 GiB), the
  revision's own total. The gate's 24,079,678,824 B is stale by 3.9 MiB and is not the
  pass/fail constant.
- No `*.incomplete` blobs remain for the repo.
- A second identical `hf download` exits 0 and fetches nothing.

## Failure handling

A 401/403 or restricted/gated-license line means stop and record the first error line
verbatim: that is an `external_access` boundary, not retry work. The revision answers an
anonymous metadata request with `gated: false`, so this is unexpected.

## Provenance

Revision metadata (`/api/models/nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB/revision/c6cc2e8ffa353403213d6b9b18aaf8eb684d705a?blobs=true`,
read 2026-12-15): `gated: false`, 118 files, 90 shards, 24,083,745,496 B. License per the
fit assessment: OpenMDW-1.1, royalty-free use and redistribution with notice retention only.
