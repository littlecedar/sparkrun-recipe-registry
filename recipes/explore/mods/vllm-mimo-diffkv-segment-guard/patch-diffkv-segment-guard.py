#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guard DiffKV Triton attention against empty split-KV segments.

MiMo-V2.6-Flash-RL on sm_121 selects TRITON_ATTN_DIFFKV (head_size=192,
head_size_v=128; FLASH_ATTN_DIFFKV is not available in the arm64 image). That
backend splits a long query's KV range into NUM_SEGMENTS_PER_SEQ segments and
reduces them in `kernel_reduce_segments_diffkv`. The pinned nightly's reduce
kernel reads every segment slot that `act_num_segments` covers, including
segments that no program visited (a prefill row whose causal keys all fall in
later segments, or a segment whose tiles are fully masked). Those slots keep
whatever the round-robin buffer held from an earlier step: typically
`segm_max = 0.0` with `segm_expsum = 0.0`.

`overall_max = tl.max(segm_max)` then takes that spurious 0.0 over the one
valid segment's true maximum, so `exp(segm_max - overall_max)` underflows to 0
for the valid segment, `overall_expsum` becomes 0, and the final
`acc = tl.where(overall_expsum == 0.0, 0.0, ...)` writes EXACTLY ZERO
attention output for that row. Every layer carries the same reduction, so the
whole decoder contributes nothing (`sparkrun nan-trace`: qkv max|x| 1.6/6.9/7.6
with attn 0.0 at every traced layer, residual == embedding at layer 0, no NaN)
and greedy decoding emits one arbitrary constant token (`lock`) to the token
limit.

Upstream has this fix in review (vllm-project/vllm#70586, "Guard empty
segments and graph-capture padding in DiffKV Triton attention", open since
2026-11-29), so the image cannot be repinned onto it yet. This mod applies the
kernel half of that PR to the image's
`vllm/v1/attention/ops/triton_unified_attention_diffkv.py`:

  1. the 2D path divides by a zero denominator; emit zeros instead of NaN.
  2. the reduce kernel returns early for graph-capture padding (seq_len <= 0).
  3. empty/unvisited segments are excluded from `overall_max`, the per-segment
     rescale is zeroed for them, and the zero-denominator fallback still emits
     zeros.

The foreground/blocked work is unchanged: a query with no visible keys still
emits zeros, matching the PR's own reference test.

The split-KV 3D dispatch is removed outright: after the reduce-kernel guards
the script forces `use_3d = False`, so every prefill and decode step runs the
single 2D tile-loop kernel and `kernel_reduce_segments_diffkv` is never
launched. That is the load-bearing change; the guards above keep the 2D
epilogue free of 0/0 on a fully masked row. The 3D path, not the guard, is
what still returned exactly-zero attention in rcpt-93ca985f7032.

Fail-closed: the script refuses to write unless every anchor matches exactly
once, so an upstream rewrite of the kernel fails the launch instead of running
unpatched. Re-anchor (and drop this mod once the image carries #70586).
"""

import importlib.util
import os
import sys
from typing import NoReturn

TARGET_REL = os.path.join("v1", "attention", "ops", "triton_unified_attention_diffkv.py")

#: Present in the patched file; a re-run must recognise its own work.
MARKER = "sparkrun: DiffKV empty-segment guard"

# (1) 2D path: a row with no visible keys has L == 0.
OLD_2D = """\
    else:
        acc = acc / L[:, None]
"""

NEW_2D = """\
    else:
        # A row with no visible keys has L == 0; zeros, not NaN. %(marker)s.
        acc = tl.where(
            L[:, None] > 0.0,
            acc / tl.where(L > 0.0, L, 1.0)[:, None],
            0.0,
        )
""" % {"marker": MARKER}

# (2) Reduce kernel: graph-capture padding rows must leave `out` untouched.
OLD_PAD = """\
    seq_len = tl.load(seq_lens_ptr + seq_idx)

    tiles_per_segment = cdiv_fn(seq_len, NUM_SEGMENTS_PER_SEQ * TILE_SIZE)
"""

NEW_PAD = """\
    seq_len = tl.load(seq_lens_ptr + seq_idx)
    if seq_len <= 0:
        # Graph-capture padding: leave `out` untouched. %(marker)s.
        return

    tiles_per_segment = cdiv_fn(seq_len, NUM_SEGMENTS_PER_SEQ * TILE_SIZE)
""" % {"marker": MARKER}

# (3) Reduce kernel: empty/unvisited segments must not set overall_max.
OLD_REDUCE = """\
    segm_max = tl.load(segm_max_ptr + segm_offset, mask=segm_mask, other=float("-inf"))
    overall_max = tl.max(segm_max)
    # Graph-capture dummy lengths can leave a query with no causal keys.
    overall_max = tl.where(overall_max > float("-inf"), overall_max, 0.0)

    segm_expsum = tl.load(segm_expsum_ptr + segm_offset, mask=segm_mask, other=0.0)
    segm_expsum = segm_expsum * tl.exp(segm_max - overall_max)
    overall_expsum = tl.sum(segm_expsum)
"""

NEW_REDUCE = """\
    segm_max = tl.load(segm_max_ptr + segm_offset, mask=segm_mask, other=float("-inf"))
    segm_expsum = tl.load(segm_expsum_ptr + segm_offset, mask=segm_mask, other=0.0)
    # Empty segments must not set the maximum. Unvisited segments retain
    # the M=-inf,L=1 initial state. %(marker)s.
    valid_segment = (
        segm_mask
        & (segm_expsum > 0.0)
        & (segm_expsum < float("inf"))
        & (segm_max > float("-inf"))
        & (segm_max < float("inf"))
    )
    segm_max = tl.where(valid_segment, segm_max, float("-inf"))
    overall_max = tl.max(segm_max)
    safe_overall_max = tl.where(overall_max > float("-inf"), overall_max, 0.0)

    segment_scale = tl.where(valid_segment, tl.exp(segm_max - safe_overall_max), 0.0)
    segm_expsum = tl.where(valid_segment, segm_expsum, 0.0) * segment_scale
    overall_expsum = tl.sum(segm_expsum)
""" % {"marker": MARKER}

OLD_ACC = """\
    segm_output = tl.load(
        segm_output_ptr + segm_output_offset,
        mask=segm_mask[:, None] & dim_mask[None, :],
        other=0.0,
    )
    segm_output *= tl.exp(segm_max - overall_max)[:, None]
    acc_sum = tl.sum(segm_output, axis=0)
    acc = tl.where(overall_expsum == 0.0, 0.0, acc_sum / overall_expsum)
"""

NEW_ACC = """\
    segm_output = tl.load(
        segm_output_ptr + segm_output_offset,
        mask=valid_segment[:, None] & dim_mask[None, :],
        other=0.0,
    )
    segm_output *= segment_scale[:, None]
    acc_sum = tl.sum(segm_output, axis=0)
    safe_expsum = tl.where(overall_expsum > 0.0, overall_expsum, 1.0)
    acc = tl.where(overall_expsum > 0.0, acc_sum / safe_expsum, 0.0)
"""

# (5) Launcher: never dispatch the split-KV 3D path or its reduce kernel.
OLD_FORCE = """\
        or is_batch_invariant
    )
"""

NEW_FORCE = """\
        or is_batch_invariant
    )
    # %(marker)s: the 3D split-KV reduction zeroes attention on this geometry;
    # run the 2D tile-loop kernel for every prefill and decode batch instead.
    use_3d = False
""" % {"marker": MARKER}

REPLACEMENTS = [
    (OLD_2D, NEW_2D),
    (OLD_FORCE, NEW_FORCE),
    (OLD_PAD, NEW_PAD),
    (OLD_REDUCE, NEW_REDUCE),
    (OLD_ACC, NEW_ACC),
]


def die(msg: str) -> NoReturn:
    print(f"patch-diffkv-segment-guard: ERROR: {msg}")
    sys.exit(1)


def locate_op() -> str:
    """Resolve the DiffKV attention op without importing the engine as root."""
    spec = importlib.util.find_spec("vllm")
    if spec is None or not spec.origin:
        die("cannot import vllm; is this the vLLM image?")
    path = os.path.join(os.path.dirname(os.path.realpath(spec.origin)), TARGET_REL)
    if not os.path.isfile(path):
        die(f"resolved vllm package has no {TARGET_REL}: {path}")
    return path


def patch_source(src: str) -> str:
    """The patched module text; raises LookupError when an anchor is gone."""
    if MARKER in src:
        return src
    for idx, (old, new) in enumerate(REPLACEMENTS, start=1):
        hits = src.count(old)
        if hits != 1:
            raise LookupError(
                f"anchor {idx}/{len(REPLACEMENTS)} matched {hits} time(s), "
                "expected 1: upstream changed the DiffKV reduce kernel; "
                "re-anchor against the image before launch"
            )
        src = src.replace(old, new)
    return src


def main() -> int:
    path = locate_op()
    print(f"target: {path}")

    with open(path, encoding="utf-8") as fh:
        src = fh.read()

    try:
        candidate = patch_source(src)
    except LookupError as exc:
        die(str(exc))

    if candidate == src:
        print("already patched, nothing to write")
        return 0

    try:
        compile(candidate, path, "exec")
    except SyntaxError as exc:
        die(f"patched source failed to compile: {exc}")

    before = os.stat(path)
    tmp = f"{path}.sparkrun.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(candidate)
    os.chown(tmp, before.st_uid, before.st_gid)
    os.chmod(tmp, before.st_mode & 0o7777)
    os.replace(tmp, path)

    after = os.stat(path)
    if (after.st_uid, after.st_gid) != (before.st_uid, before.st_gid):
        die("failed to preserve file ownership after patch")
    print(f"patched: {path} (uid={after.st_uid} gid={after.st_gid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
