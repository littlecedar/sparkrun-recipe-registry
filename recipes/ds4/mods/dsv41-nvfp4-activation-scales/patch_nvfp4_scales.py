#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Map a DS4.1 ModelOpt NVFP4 checkpoint's routed-expert activation scales.

The checkpoint ships, per routed expert, ``w13_input_scale`` (fused gate/up)
and ``w2_input_scale`` (down). vLLM registers those on the MoERunner's
``routed_experts`` child, so a loader that looks up the plain
``.experts.<leaf>`` name raises ``KeyError`` and EngineCore never starts --
the measured failure of item-bb83e6c1048a on three attempts.

This patch is surgical and idempotent, not a file replacement: the b12x image
carries its own fork edits (load-format ``b12x``, MoE backends), and reverting
them to a sibling image's whole files would trade one dead boot for another.

Two edits, each anchored and counted:

1. ``model_executor/model_loader/weight_utils.py`` -- add ``w13_input_scale``
   and ``w2_input_scale`` to ``expert_param_suffixes`` so the image's own
   ``maybe_remap_moe_expert_param_name`` treats them as expert parameters.
   Best-effort: newer loaders resolve the reroute elsewhere, so a missing
   anchor prints a warning instead of failing.
2. ``models/deepseek_v4*/nvidia/model.py`` -- inside the expert branch of
   ``load_weights``, rewrite ``.experts.`` to ``.experts.routed_experts.``
   when the rerouted name is registered, and replace the unguarded
   ``params_dict[name_mapped]`` with a lookup that fails closed, naming the
   tensor. Skipping an input scale would silently change W4A4 numerics, so
   the error is the correct outcome when the parameter truly is absent.

Both edits leave the marker string in place; a second run is a no-op.

Run:
    python3 patch_nvfp4_scales.py [--vllm-base DIR]
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import py_compile
import sys

MARKER = "dsv41-nvfp4-activation-scales"

MODEL_CANDIDATES = (
    "models/deepseek_v4_1/nvidia/model.py",
    "models/deepseek_v4/nvidia/model.py",
)
WEIGHT_UTILS = "model_executor/model_loader/weight_utils.py"

SCALE_LIST_ANCHOR = "    expert_param_suffixes = [\n"
SCALE_ENTRIES = '        "w13_input_scale",\n        "w2_input_scale",\n'

EXPERT_LOOP_ANCHOR = "                    for mapping in expert_mapping:\n"
EXPERT_REMAP = (
    f"                    # {MARKER}: a 1017 NVFP4 checkpoint keys routed\n"
    "                    # experts as .experts.routed_experts.*; map the plain\n"
    "                    # .experts.* spelling (w13_input_scale / w2_input_scale\n"
    "                    # included) onto the registered parameter so the lookup\n"
    "                    # below resolves instead of raising KeyError.\n"
    "                    if \".experts.\" in name and \".experts.routed_experts.\" not in name:\n"
    "                        _routed = name.replace(\n"
    "                            \".experts.\", \".experts.routed_experts.\", 1\n"
    "                        )\n"
    "                        if _routed in params_dict:\n"
    "                            name = _routed\n"
)

PARAM_LOOKUP_ANCHOR = "                        param = params_dict[name_mapped]\n"
# Mirrors the precedent at recipes/explore/mods/hy4-sm121-patch/patch/model.py:
# a per-expert activation scale is registered on the routed_experts child, so a
# mapping that drops the child is retried with it before any failure. Only the
# scale leaves get this second chance; weights already resolve through the
# image's own expert mapping.
PARAM_LOOKUP_GUARD = (
    "                        param = params_dict.get(name_mapped)\n"
    "                        if param is None and (\n"
    "                            name_mapped.endswith(\"_input_scale\")\n"
    "                            and \".experts.routed_experts.\" not in name_mapped\n"
    "                        ):\n"
    "                            _routed_mapped = name_mapped.replace(\n"
    "                                \".experts.\", \".experts.routed_experts.\", 1\n"
    "                            )\n"
    "                            if _routed_mapped in params_dict:\n"
    "                                name_mapped = _routed_mapped\n"
    "                                param = params_dict[name_mapped]\n"
    "                        if param is None:\n"
    "                            raise RuntimeError(\n"
    f"                                \"{MARKER}: checkpoint tensor \"\n"
    "                                f\"{name!r} maps to unregistered parameter \"\n"
    "                                f\"{name_mapped!r}. The routed-expert \"\n"
    "                                \"activation scale has no registered \"\n"
    "                                \"parameter; refusing to load without it \"\n"
    "                                \"(skipping it changes W4A4 numerics).\"\n"
    "                            )\n"
)


def log(message: str) -> None:
    print(f"[{MARKER}] {message}", flush=True)


def die(message: str) -> "None":
    log(f"FATAL: {message}")
    raise SystemExit(1)


def resolve_vllm_base(explicit: str | None) -> str:
    if explicit:
        base = os.path.abspath(explicit)
    else:
        spec = importlib.util.find_spec("vllm")
        if spec is None or spec.origin is None:
            die("could not import vllm; pass --vllm-base explicitly")
        base = os.path.dirname(spec.origin)
    if not os.path.isdir(base):
        die(f"vllm package dir does not exist: {base}")
    return base


def compile_file(path: str) -> None:
    try:
        py_compile.compile(path, doraise=True)
    except py_compile.PyCompileError as exc:
        die(f"patched file does not compile: {path}: {exc}")


def patch_weight_utils(base: str) -> None:
    path = os.path.join(base, WEIGHT_UTILS)
    if not os.path.isfile(path):
        log(f"WARNING: {WEIGHT_UTILS} absent; the model.py remap still applies")
        return
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    if '"w13_input_scale"' in text and '"w2_input_scale"' in text:
        log(f"{WEIGHT_UTILS}: input-scale suffixes already present")
        return
    if text.count(SCALE_LIST_ANCHOR) != 1:
        log(
            "WARNING: no single expert_param_suffixes anchor in "
            f"{WEIGHT_UTILS}; leaving the image's remap helper untouched (the "
            "model.py remap is the load-bearing edit)"
        )
        return
    patched = text.replace(
        SCALE_LIST_ANCHOR, SCALE_LIST_ANCHOR + SCALE_ENTRIES, 1
    )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(patched)
    compile_file(path)
    log(f"{WEIGHT_UTILS}: added w13_input_scale / w2_input_scale suffixes")


def patch_model(base: str) -> bool:
    targets = [
        rel for rel in MODEL_CANDIDATES if os.path.isfile(os.path.join(base, rel))
    ]
    if not targets:
        die(
            "no deepseek_v4*/nvidia/model.py under "
            f"{base} (looked for {', '.join(MODEL_CANDIDATES)})"
        )
    patched_or_marked = 0
    for rel in targets:
        path = os.path.join(base, rel)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        if MARKER in text:
            log(f"{rel}: already patched")
            patched_or_marked += 1
            continue
        # An image may ship both model trees; only the one whose loader has
        # the measured code path is ours to edit. The sibling is a skip, not
        # a failure -- and a wrong count is a skip with its reason logged.
        loop_hits = text.count(EXPERT_LOOP_ANCHOR)
        lookup_hits = text.count(PARAM_LOOKUP_ANCHOR)
        if loop_hits != 1 or lookup_hits != 1:
            log(
                f"{rel}: not the measured loader (expert loop x{loop_hits}, "
                f"unmapped lookup x{lookup_hits}); skipping"
            )
            continue
        patched = text.replace(
            EXPERT_LOOP_ANCHOR, EXPERT_REMAP + EXPERT_LOOP_ANCHOR, 1
        ).replace(PARAM_LOOKUP_ANCHOR, PARAM_LOOKUP_GUARD, 1)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(patched)
        compile_file(path)
        log(f"{rel}: routed-expert remap + fail-closed scale lookup installed")
        patched_or_marked += 1
    if patched_or_marked == 0:
        die(
            "no candidate loader matched the measured anchors "
            f"({', '.join(targets)}); re-derive the patch from the new launch.log"
        )
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--vllm-base",
        default=None,
        help="vllm package directory (default: resolved by importing vllm)",
    )
    args = parser.parse_args()
    base = resolve_vllm_base(args.vllm_base)
    log(f"patching vllm at {base}")
    patch_weight_utils(base)
    if not patch_model(base):
        die("model patch did not apply")
    log("done")


if __name__ == "__main__":
    main()
