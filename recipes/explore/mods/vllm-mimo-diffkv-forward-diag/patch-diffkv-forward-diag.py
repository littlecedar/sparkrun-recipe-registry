#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Instrument the DiffKV attention forward for the open zero-output defect.

MiMo-V2.6-Flash-RL on sm_121 serves every layer through
TRITON_ATTN_DIFFKV (`mimo_v2.py:354`). Three receipts show finite qkv
activations next to an attention output of exactly 0.0 at every traced layer,
with no NaN/inf, so the model decodes one arbitrary constant token (`lock`).
The empty-segment guard, the KV-cache-layout reading, a backend override and an
engine repin were each ruled out against the pinned engine
(0.35.0rc1.dev499+gf07ca0633):

  * the reduce mask (`act_num_segments`) matches the main kernel's per-segment
    early return exactly, and visited-but-empty segments store M=-inf/L=0, so
    the guard's `valid_segment` filter cannot change the result;
  * `create_kv_cache_views` hands the backend a logical `[B, H, N, C]` view
    with layout-permuted strides, so the two `transpose(1, 2)` calls produce
    the physically indexed `[B, N, H, C]` and are correct;
  * `AttentionBackend.supports_head_size_v` accepts only `head_size_v ==
    head_size`, and only the two DiffKV backends override it, so no
    `--attention-backend` override can be honored for 192/128; FLASH_ATTN_DIFFKV
    is unavailable on sm_121 and #70586 is unmerged, leaving nothing to repin
    onto.

This mod therefore changes no arithmetic. It wraps the DiffKV forward with a
read-only probe that prints, for metadata-less (profiling) calls and for the
first live calls of up to 16 distinct layers:

  * `attn_metadata is None` (the `output.fill_(0)` path) and
    `num_actual_tokens`, query rows, sequence count and max query length;
  * the layer's sliding-window, sink state, and the raw KV-cache shape and
    strides;
  * the packed V slice's absmax after the same `transpose(1, 2)` the impl uses
    (does V actually land where the kernel reads it?), the query absmax, and
    the output absmax before and after the impl writes it.

That separates the metadata path (`num_actual_tokens == 0`, None metadata)
from a cache-pack or kernel-loop path in one boot. Lines go to stdout/stderr of
the serving process, which the support harvest already captures in the node
log. The helper caps itself at two live calls per layer and 16 layers, so a
long decode does not flood the log.

Fail-closed: the script refuses to write unless both anchors match exactly
once. It is idempotent through the marker, and it never writes outside the
image's site-packages (the container is disposable; /cache is untouched).
"""

import importlib.util
import os
import sys
from typing import NoReturn

TARGET_REL = os.path.join("v1", "attention", "backends", "triton_attn_diffkv.py")

#: Present in the patched file; a re-run must recognise its own work.
MARKER = "sparkrun: DiffKV forward diagnostic"

ENTER_ANCHOR = """\
        if output_scale is not None or output_block_scale is not None:
"""

ENTER_NEW = """\
        _sparkrun_diag_state = _sparkrun_diag_enter(
            layer, attn_metadata, query, kv_cache, output, self.head_size
        )
        if output_scale is not None or output_block_scale is not None:
"""

EXIT_ANCHOR = """\
        return output
"""

EXIT_NEW = """\
        _sparkrun_diag_exit(_sparkrun_diag_state, output)
        return output
"""

DIAG = '''
# %(marker)s: read-only metadata and tensor probe for the zero-output defect.
_SPARKRUN_DIAG = {"none": 0, "live": 0, "per_layer": {}}
_SPARKRUN_DIAG_MAX_LAYERS = 16


def _sparkrun_diag_absmax(tensor):
    try:
        if tensor is None or tensor.numel() == 0:
            return None
        return float(tensor.detach().abs().max().item())
    except Exception:
        return None


def _sparkrun_diag_enter(layer, attn_metadata, query, kv_cache, output, head_size):
    state = {"skip": True}
    try:
        name = str(
            getattr(layer, "layer_name", None)
            or getattr(layer, "prefix", None)
            or type(layer).__name__
        )
        if attn_metadata is None:
            if _SPARKRUN_DIAG["none"] >= 2:
                return state
            _SPARKRUN_DIAG["none"] += 1
            kind = "none"
        else:
            seen = _SPARKRUN_DIAG["per_layer"].get(name, 0)
            if seen >= 2 or (
                name not in _SPARKRUN_DIAG["per_layer"]
                and len(_SPARKRUN_DIAG["per_layer"]) >= _SPARKRUN_DIAG_MAX_LAYERS
            ):
                return state
            _SPARKRUN_DIAG["per_layer"][name] = seen + 1
            _SPARKRUN_DIAG["live"] += 1
            kind = "live"
        state["skip"] = False
        shape = tuple(kv_cache.shape) if kv_cache is not None else None
        stride = tuple(kv_cache.stride()) if kv_cache is not None else None
        value = None
        if kv_cache is not None:
            try:
                value = kv_cache.transpose(1, 2)[..., head_size:]
            except Exception:
                value = None
        meta = attn_metadata
        print(
            "vllm-diffkv-diag"
            f" kind={kind}"
            f" layer={name}"
            f" num_actual={getattr(meta, 'num_actual_tokens', None)}"
            f" query_rows={None if query is None else int(query.shape[0])}"
            f" seqs={None if meta is None else int(meta.seq_lens.numel())}"
            f" max_query_len={getattr(meta, 'max_query_len', None)}"
            f" sliding={getattr(layer, 'sliding_window', None)}"
            f" has_sinks={getattr(layer, 'sinks', None) is not None}"
            f" cache_shape={shape} cache_stride={stride}"
            f" cache_absmax={_sparkrun_diag_absmax(kv_cache)}"
            f" v_absmax={_sparkrun_diag_absmax(value)}"
            f" q_absmax={_sparkrun_diag_absmax(query)}"
            f" out_pre={_sparkrun_diag_absmax(output)}",
            flush=True,
        )
    except Exception as exc:
        print(f"vllm-diffkv-diag enter-error {exc!r}", flush=True)
    return state


def _sparkrun_diag_exit(state, output):
    if state.get("skip"):
        return
    try:
        print(
            "vllm-diffkv-diag exit"
            f" out_post={_sparkrun_diag_absmax(output)}",
            flush=True,
        )
    except Exception as exc:
        print(f"vllm-diffkv-diag exit-error {exc!r}", flush=True)
''' % {"marker": MARKER}


def die(msg: str) -> NoReturn:
    print(f"patch-diffkv-forward-diag: ERROR: {msg}")
    sys.exit(1)


def locate_op() -> str:
    """Resolve the DiffKV backend without importing the engine as root."""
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
    for idx, (old, new) in enumerate(
        ((ENTER_ANCHOR, ENTER_NEW), (EXIT_ANCHOR, EXIT_NEW)), start=1
    ):
        hits = src.count(old)
        if hits != 1:
            raise LookupError(
                f"anchor {idx}/2 matched {hits} time(s), expected 1: upstream "
                "changed the DiffKV forward; re-anchor against the image "
                "before launch"
            )
        src = src.replace(old, new)
    return src.rstrip() + "\n" + DIAG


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
        print("already instrumented, nothing to write")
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
    print(f"instrumented: {path} (uid={after.st_uid} gid={after.st_gid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
