#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Acceptance rung (i) for the Xing4.1 sparse-MLA route: imports and envelope.

No GPU, no weights, no boot. This runs at every launch, after the patch, and
fails the launch when the port is not in the state the boot will assume:

* the patched module is importable and its whitelist admits the Xing4.1
  `DeepseekV32ForCausalLM` on sm_12 with fp8_e4m3 KV, while a bf16 boot on the
  same arch is still refused (the unchanged non-fp8 behaviour);
* FlashInfer ships the SM120/121 sparse-MLA kernel this route calls;
* the kernel envelope admits Xing4.1's served shape on GB10 at TP=4.

The envelope is FlashInfer's own static, GPU-less table
(`supported_sparse_mla_sm120_configs`), so this prediction needs no device.
Rung (ii), the 4-node boot past the first decode CUDA-graph capture, and rung
(iii)-(iv), the decode request and the performance cell, need the quartet.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import sys
from typing import NoReturn

# Xing4.1 Preview served shape, from the pinned checkpoint's config.json:
# num_attention_heads 128 across TP=4 = 32 query heads per rank, index_topk
# 2048 (no sliding window in this DSA config), index_n_heads 64, and
# kv_lora_rank 512 + qk_rope_head_dim 64 => d_qk 576, 656 B/token packed pool.
INDEX_TOPK = 2048
HEADS_PER_RANK = 32
PAGE_BLOCK_SIZE = 64
D_QK = 576
BYTES_PER_TOKEN = 656
FLASHINFER_MIN = (0, 7, 0)

MARKER = "sparkrun: Xing4.1 Preview serves the same packed DSA cache"
MODULE = "sglang.kernels.ops.attention.flash_mla_sm120"


def die(msg: str) -> NoReturn:
    print(f"verify-xing41-flashinfer-sparse: ERROR: {msg}")
    sys.exit(1)


def module_source(module: str) -> str:
    spec = importlib.util.find_spec(module)
    if spec is None or not spec.origin:
        die(f"cannot locate {module}")
    with open(spec.origin, encoding="utf-8") as fh:
        return fh.read()


def check_markers() -> None:
    src = module_source(MODULE)
    if MARKER not in src:
        die(f"{MODULE} is missing its patch marker {MARKER!r}")
    print(f"patch marker ok: {MODULE}")


def version_tuple(text: str) -> tuple[int, ...]:
    found = re.match(r"(\d+)\.(\d+)\.(\d+)", text)
    if not found:
        die(f"cannot parse FlashInfer version {text!r}")
    return tuple(int(part) for part in found.groups())


def check_patched_behaviour() -> None:
    smoke = importlib.import_module(MODULE)
    import torch

    admitted = smoke._validate_flashinfer_sparse_mla_backend(
        model_arch="DeepseekV32ForCausalLM",
        device_sm_major=12,
        kv_cache_dtype=torch.float8_e4m3fn,
        prefill_impl="flashinfer_sparse_mla",
        decode_impl="flashinfer_sparse_mla",
    )
    if not admitted:
        die("the SM12x sparse whitelist does not allocate Xing4.1's workspace")

    # Negative control: the patch must not widen the gate past fp8_e4m3. The
    # unpatched whitelist raises ValueError for a non-GLM arch, so only a
    # truthy return (or an exception of another kind) is a failure here.
    try:
        widened = smoke._validate_flashinfer_sparse_mla_backend(
            model_arch="DeepseekV32ForCausalLM",
            device_sm_major=12,
            kv_cache_dtype=torch.bfloat16,
            prefill_impl="flashinfer_sparse_mla",
            decode_impl="flashinfer_sparse_mla",
        )
    except ValueError:
        widened = False
    if widened:
        die("the whitelist now admits a bf16 Xing4.1 boot; refusing")
    print("patched behaviour ok: Xing4.1 fp8 workspace admitted, bf16 refused")


def check_flashinfer() -> None:
    import flashinfer

    version = getattr(flashinfer, "__version__", "")
    if version_tuple(version) < FLASHINFER_MIN:
        die(f"FlashInfer {version} predates {FLASHINFER_MIN}: no SM120 sparse MLA")
    print(f"flashinfer {version}")

    configs = flashinfer.mla.supported_sparse_mla_sm120_configs()
    # kv_scale_format="arbitrary_fp32" at d_qk 576 selects GLM_NSA; the
    # DSv3.2 family is the same kernel, ABI and constants.
    for family in ("glm_nsa", "dsv3_2"):
        if family not in configs:
            die(f"FlashInfer {version} has no {family} sparse-MLA config")
        config = configs[family]
        if (
            config.d_qk != D_QK
            or config.bytes_per_token != BYTES_PER_TOKEN
            or config.max_num_tokens < 1
        ):
            die(
                f"{family}: d_qk {config.d_qk}, {config.bytes_per_token} B/token "
                f"-- expected {D_QK} and {BYTES_PER_TOKEN}"
            )

    decoded = configs["glm_nsa"]
    if INDEX_TOPK % 64:
        # FlashInfer's ordinary prefill requires topk % 64 == 0.
        die(f"index_topk {INDEX_TOPK} is not a multiple of 64")
    if not decoded.supports_decode(
        num_heads=HEADS_PER_RANK,
        topk=INDEX_TOPK,
        page_block_size=PAGE_BLOCK_SIZE,
    ):
        die(
            f"glm_nsa does not admit {HEADS_PER_RANK} heads at topk "
            f"{INDEX_TOPK}, page {PAGE_BLOCK_SIZE}"
        )
    print(
        f"envelope ok: glm_nsa d_qk {decoded.d_qk}, "
        f"{decoded.bytes_per_token} B/token, decode <= "
        f"{decoded.max_num_tokens} tokens, topk {INDEX_TOPK}, "
        f"page {PAGE_BLOCK_SIZE} ({HEADS_PER_RANK} heads per rank)"
    )


def report_device() -> None:
    import torch

    if not torch.cuda.is_available():
        print("device: no CUDA visible to this process (mod ran without a GPU)")
        return
    major, minor = torch.cuda.get_device_capability()
    print(f"device: sm_{major}{minor} {torch.cuda.get_device_name()}")
    if (major, minor) != (12, 1):
        # Not fatal: the shim is keyed on major == 12, and a different board
        # changes the record, not the patch.
        print("note: this is not the GB10 target; the route still gates on sm_12x")


def main() -> int:
    # Before any sglang import: FlashInfer must not build a kernel on the way
    # to a pure-Python capability table.
    os.environ.setdefault("FLASHINFER_DISABLE_JIT", "1")
    check_markers()
    check_patched_behaviour()
    check_flashinfer()
    report_device()
    print("rung (i) ok: import + envelope")
    return 0


if __name__ == "__main__":
    sys.exit(main())
