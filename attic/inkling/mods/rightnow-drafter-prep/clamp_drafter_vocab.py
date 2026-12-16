#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Post-build step for `rightnow-drafter-prep`.
"""Clamp the prepared DFlash2 drafter to the base model's unpadded vocabulary.

    python3 clamp_drafter_vocab.py <model dir> <prepared dir>

Why: vLLM 0.35.0rc1.dev597+ (vllm/vllm-openai:nightly@sha256:2b0f027f...)
asserts `draft_vocab_size <= vocab_size` in its probabilistic dflash path
(vllm/v1/worker/gpu/spec_decode/rejection_sampler_utils.py). Inkling 2 Mini
declares `text_config.vocab_size` 201024 (padded) but
`text_config.unpadded_vocab_size` 200058, while the prepared drafter -- the
published DFlash2 weights plus the base embedding table the vendored build
writes -- is 201024 rows wide. The engine compares the draft logits cache
(201024) against the target (200058) and refuses to start, deterministically,
after the weights load. The previous nightly digest (3f80650e...) did not.

This is a post-build clamp, not a training step: every tensor whose leading
dimension is the padded width is sliced to the unpadded width (the drafter's
vocab-shaped rows), and `<out>/config.json` gets `vocab_size` (and any
declared `draft_vocab_size`, at the top level and inside `dflash_config`)
rewritten to match. The base config decides the widths:
`text_config.unpadded_vocab_size` > top-level `unpadded_vocab_size` against
`text_config.vocab_size` > top-level `vocab_size`. A base that declares no
unpadded width, or nothing wider than it, makes this a no-op that exits 0
before importing torch (the stdlib-only test harness imports the two pure
helpers below).

FAIL-CLOSED: a tensor whose leading dimension exceeds the target but is not
the padded vocabulary width is named and aborts the preparation, so a
differently-shaped artefact is never published. The weight file and config
are replaced atomically; the caller publishes the whole directory with one
rename afterwards.

Prints one JSON line with what it read and sliced.
"""
import json
import os
import pathlib
import sys


def resolve_target_vocab(config):
    """Return (target, padded) from a base model config, or (None, None).

    `target` is the unpadded vocabulary width the engine serves; `padded` is
    the declared vocabulary width the prepared drafter's tensors use. A config
    with no declared unpadded width wider than the padded one maps to
    (None, None) -- the clamp is then a no-op.
    """
    if not isinstance(config, dict):
        return None, None
    text = config.get("text_config")
    if not isinstance(text, dict):
        text = {}

    def _int(value):
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    padded = _int(text.get("vocab_size"))
    if padded is None:
        padded = _int(config.get("vocab_size"))
    target = _int(text.get("unpadded_vocab_size"))
    if target is None:
        target = _int(config.get("unpadded_vocab_size"))
    if padded is None or target is None or target >= padded:
        return None, None
    return target, padded


def slice_plan(shapes, target, padded):
    """Split tensor names into (clamp, oversized) for the declared widths.

    `clamp` are the tensors whose leading dimension is the padded vocabulary
    width -- the rows that get sliced to `target`. `oversized` are tensors
    wider than `target` that are not vocab-shaped; publishing one is a shape
    error, so the caller fails closed naming the first.
    """
    clamp, oversized = [], []
    for name in sorted(shapes):
        shape = shapes[name]
        lead = shape[0] if shape else None
        if lead == padded:
            clamp.append(name)
        elif isinstance(lead, int) and lead > target:
            oversized.append(name)
    return clamp, oversized


def _write_sidecar(out, target, padded, clamped):
    """Record the clamp for run.sh's `.complete` sentinel, then get deleted."""
    path = out / ".vocab_clamp.json"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"target_vocab": target, "padded_vocab": padded, "sliced": clamped},
                  fh, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())


def main(argv):
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    model_dir, out = (pathlib.Path(x) for x in argv)

    try:
        with open(model_dir / "config.json", encoding="utf-8") as fh:
            base = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"FATAL: cannot read the base config: {exc}", file=sys.stderr)
        return 1
    target, padded = resolve_target_vocab(base)
    if target is None:
        print(json.dumps({"state": "skipped", "target_vocab": None, "padded_vocab": None,
                          "sliced": [], "reason": "base declares no unpadded vocab width"}))
        return 0

    weight = out / "model.safetensors"
    from safetensors import safe_open

    with safe_open(str(weight), framework="pt") as handle:
        shapes = {name: list(handle.get_slice(name).get_shape()) for name in handle.keys()}
    clamped, oversized = slice_plan(shapes, target, padded)
    if oversized:
        name = oversized[0]
        print(json.dumps({"state": "failed", "tensor": name,
                          "leading_dimension": shapes[name][0], "target_vocab": target}),
              file=sys.stderr)
        print(f"FATAL: {name} has leading dimension {shapes[name][0]} > target vocab "
              f"{target}; refusing to publish a drafter the engine cannot load",
              file=sys.stderr)
        return 1
    if not clamped:
        _write_sidecar(out, target, padded, [])
        print(json.dumps({"state": "noop", "target_vocab": target, "padded_vocab": padded,
                          "sliced": []}))
        return 0

    from safetensors.torch import load_file, save_file

    tensors = load_file(str(weight))
    for name in clamped:
        old_shape = list(tensors[name].shape)
        tensors[name] = tensors[name][:target].contiguous()
        print(f"clamped {name}: {old_shape} -> {list(tensors[name].shape)}")

    tmp_weight = out / (weight.name + ".clamp-tmp")
    try:
        save_file(tensors, str(tmp_weight))
        os.replace(tmp_weight, weight)
    finally:
        if tmp_weight.exists():
            tmp_weight.unlink()

    config_path = out / "config.json"
    try:
        with open(config_path, encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"FATAL: cannot read the prepared config: {exc}", file=sys.stderr)
        return 1
    config["vocab_size"] = target
    if "draft_vocab_size" in config:
        config["draft_vocab_size"] = target
    inner = config.get("dflash_config")
    if isinstance(inner, dict) and "draft_vocab_size" in inner:
        inner["draft_vocab_size"] = target
    tmp_config = out / (config_path.name + ".clamp-tmp")
    try:
        with open(tmp_config, "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=1)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_config, config_path)
    finally:
        if tmp_config.exists():
            tmp_config.unlink()

    _write_sidecar(out, target, padded, clamped)
    print(json.dumps({"state": "clamped", "target_vocab": target, "padded_vocab": padded,
                      "sliced": clamped}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
