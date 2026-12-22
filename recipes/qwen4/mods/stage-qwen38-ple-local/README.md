---
name: stage-qwen38-ple-local
description: >
  Stage the Qwen3.8-Flash-Next PLE n-gram table shards on the node-local
  sparkrun runtime cache and serve a symlink tree over the HF snapshot.
---

# Why this mod exists

`local-inference-lab/Qwen3.8-Flash-Next-NVFP4` serves on one DGX Spark (TP=1)
with `VLLM_PLE_TABLE_MEMORY=disk`, which reads the PLE n-gram table from the
checkpoint files on every engine step. When `/cache/huggingface` lives on BeeGFS,
those O_DIRECT random reads stall the engine core: the 2026-11-03 ladder logged
40 `spent 62 s in one engine step` warnings and ttfr 60.5 / 127.0 / 262.3 /
442.2 s, against 1.1 / 2.1 / 4.4 / 8.5 s on the 2026-10-18 node-local control
with the same image and checkpoint.

The table is 16 files (`model-00026-of-00041.safetensors` through
`model-00041-of-00041.safetensors`): 128 PLE shards = 256 index keys (128
`shard_<0..127>.weight` + 128 `weight_scale`), **28.80 GB = 26.82 GiB** on disk;
`model-00026` also carries three small PLE header tensors. The cached table is
pinned NVFP4, so the 28.80 GB is the per-node cache footprint.

## Contents

- [What it does](#what-it-does)
- [Failure mode](#failure-mode)
- [What this mod does NOT claim](#what-this-mod-does-not-claim)

## What it does

1. **Guards before writing.** Refuses `/cache/runtime` unless it is sparkrun's
   runtime-cache bind mount (device differs from `/`, so it is not the container
   overlay) on a local filesystem (`stat -f -c %T` must be ext2/ext3/ext4,
   xfs or btrfs; FUSE/BeeGFS/NFS/overlay are rejected).
2. **Resolves the pinned snapshot** from `SPARKRUN_MODEL_PATH` /
   `SPARKRUN_MODEL_REVISION` (or `MOD_HF_HUB` + revision), verifies it is under
   the repo's `snapshots/` directory and named for the revision, and refuses to
   guess another snapshot.
3. **Parses `config.json` and `model.safetensors.index.json`** in
   `build_tree.py`: `text_config.split_ngram_parts` drives the expected key set
   (all `shard_<0..N-1>.weight` and `.weight_scale` keys must be present and no
   unexpected PLE shard key may appear); every referenced table shard must exist.
4. **Builds the dedicated tree** `/cache/runtime/qwen38-ple-local`: recursively
   recreates the snapshot's directories, makes every non-table file a symlink
   into the read-only snapshot (config, tokenizer, index, 25 dense weight
   shards), and copies only the 16 table shards as real files. Never writes to
   `/cache/huggingface`.
5. **Copies atomically with a stamp.** Each table shard is copied to
   `<file>.partial`, size-checked against the snapshot, then renamed into place.
   The stamp lives outside the tree in `/cache/runtime/.qwen38-ple-stamps/` and
   is keyed by snapshot realpath + model revision + table names/sizes + mod
   version. A matching stamp verifies the tree's real files and skips copying; a
   different stamp rebuilds only `/cache/runtime/qwen38-ple-local`, never another
   `/cache/runtime` subtree.
6. **Checks free space** (`df -Pk`, and again in `build_tree.py`): at least
   total table bytes + 10 % must be free before a copy.
7. **Reowns** the tree and stamp directory to the uid:gid owning `/cache/runtime`
   (`chown -Rh`, so symlinks into the shared snapshot are not dereferenced) and
   logs source snapshot, table count/bytes and copy-vs-reuse.

Recipes use the tree via `defaults.served_model_dir:
/cache/runtime/qwen38-ple-local` and serve it with `--served-model-name
{served_model_name} --revision {model_revision}`; `runtime_cache: true` keeps
the mount present.

## Failure mode

Every invalid state exits non-zero and stops the launch rather than falling
back to the BeeGFS snapshot: missing/partial index coverage, missing/empty/short
table shard, size mismatch in a reused tree, a tree entry outside its dedicated
root, overlay or network runtime cache, insufficient free space, or a failed
stamp write. Re-running after deleting only `/cache/runtime/qwen38-ple-local`
rebuilds it cleanly; a partial tree without a stamp never reads as current.

## What this mod does NOT claim

It does not change the PLE memory mode (`VLLM_PLE_TABLE_MEMORY=disk` stays),
weight quantization, or model quality, and it does not prove the engine reaches
the 2026-10-18 prefill rate: if node-local staging still stalls, the open
suspect is the reader's effective depth-1 serialisation and `DiskRowCache.stats()`
must be instrumented before patching the b12x/Python reader.
