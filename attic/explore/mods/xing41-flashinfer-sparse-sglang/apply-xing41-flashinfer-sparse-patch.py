#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admit Xing4.1 Preview's DSA decode to FlashInfer's SM120/121 sparse kernel.

The pinned image (upstream sglang main 4a5c6b8f, FlashInfer 0.7.3) resolves
DSA prefill=decode=trtllm for every sm>=10, and `dsa_backend.py::_forward_trtllm`
hardcodes `backend="trtllm-gen"`. FlashInfer's trtllm-gen FMHA cubins in that
image cover SM100/103 only, so the first decode CUDA-graph capture on GB10
(sm_121) dies at `TllmGenFmhaRunner ... Unsupported architecture`.

The same image already ships the SM120/121 packed sparse-MLA kernel
(`mla/_sparse_mla_sm120`, `@supported_compute_capability([120, 121])`, the
656 B/token DSv3.2/GLM pool), and the sibling ERNIE mod boots it here with an
fp8 pool and a 384 MiB workspace. Xing4.1 is `DeepseekV32ForCausalLM` with the
same kv_lora_rank 512 + qk_rope_head_dim 64 => d_qk 576 shape. The only gate
keeping it out is `_validate_flashinfer_sparse_mla_backend` in
`sglang/kernels/ops/attention/flash_mla_sm120.py`, which admits only GLM via
`is_glm_sm12_fp8` and therefore refuses to allocate the sparse workspace for a
non-GLM arch.

This mod patches exactly that one site: it inserts a narrowly keyed early
return ahead of the GLM check, admitting `DeepseekV32ForCausalLM` on sm_12
with fp8_e4m3 KV. SM100/103 and every non-fp8 (or non-Xing) boot keep the
original expression byte for byte. The checkpoint config carries no
`add_full_attention_sink_bias`, so `dsa_backend.py`'s sink gate is left
untouched.

Fail-closed: the anchor must match exactly once (or already carry the marker).
One miss aborts the launch and writes nothing, because a half-port boots into
the trtllm-gen crash this mod exists to remove.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import NoReturn

MARKER = "sparkrun: Xing4.1 Preview serves the same packed DSA cache"

OLD_WHITELIST = "    if uses_flashinfer_sparse_mla and not is_glm_sm12_fp8:\n"
NEW_WHITELIST = (
    "    # sparkrun: Xing4.1 Preview serves the same packed DSA cache\n"
    "    # DeepseekV32ForCausalLM writes the same 656 B/token DSv3.2 DSA\n"
    "    # pool (d_qk 576) that this kernel executes on sm_12x with fp8 KV.\n"
    "    # Only the GLM arch check kept it out; admit that exact combination\n"
    "    # and leave SM100/103 plus every non-fp8 boot unchanged.\n"
    "    is_xing41_sm12_fp8 = (\n"
    '        model_arch == "DeepseekV32ForCausalLM"\n'
    "        and device_sm_major == 12\n"
    "        and kv_cache_dtype == torch.float8_e4m3fn\n"
    "        and not _is_hip\n"
    "    )\n"
    "    if is_xing41_sm12_fp8:\n"
    "        return True\n"
    + OLD_WHITELIST
)


def die(msg: str) -> NoReturn:
    print(f"apply-xing41-flashinfer-sparse-patch: ERROR: {msg}")
    sys.exit(1)


def locate(module: str) -> str:
    """Resolve a module of the installed sglang, not a hardcoded path."""
    spec = importlib.util.find_spec(module)
    if spec is None or not spec.origin:
        die(
            f"cannot import {module}; is sglang installed and importable in "
            "this container?"
        )
    if not os.path.isfile(spec.origin):
        die(f"{module} resolved to a non-file path: {spec.origin}")
    return os.path.realpath(spec.origin)


def replace_once(text: str, old: str, new: str, name: str, path: str) -> str:
    count = text.count(old)
    if count != 1:
        die(
            f"[{name}] anchor found {count} time(s) in {path}; refusing to "
            "launch. The pinned image's source moved -- re-read the site "
            "against recipes/explore/mods/xing41-flashinfer-sparse-sglang/"
            "README.md before adapting."
        )
    return text.replace(old, new)


def patch_flash_mla(path: str, src: str) -> str:
    if MARKER in src:
        if "    if is_xing41_sm12_fp8:\n" not in src:
            die(
                f"half-patched {path}: the marker is present without its "
                "early return. That is the silent-wrong-logits state; "
                "refusing to launch."
            )
        print("[whitelist] already patched; skipping")
        return src
    return replace_once(src, OLD_WHITELIST, NEW_WHITELIST, "whitelist", path)


TARGETS = (
    ("sglang.kernels.ops.attention.flash_mla_sm120", patch_flash_mla),
)


def main() -> int:
    staged: list[tuple[str, str]] = []
    for module, patcher in TARGETS:
        path = locate(module)
        print(f"target: {module} -> {path}")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        patched = patcher(path, src)
        if patched == src:
            continue
        try:
            # Never let a bad substitution land on disk, even transiently.
            compile(patched, path, "exec")
        except SyntaxError as exc:
            die(f"{path} would not compile after patching: {exc}")
        staged.append((path, patched))

    if not staged:
        print("nothing to write: the site already carries its marker")
        return 0
    # Write only once every target is clean, so a miss cannot leave a
    # half-ported tree behind.
    for path, patched in staged:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(patched)
        print(f"patched: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
