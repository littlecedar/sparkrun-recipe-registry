#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Post-patch gate: assert the device fix and staging-buffer release are live.

Runs after apply-fastsafetensors-tp2-patch.py in the same container. The
device fix counts whether it carries the mod's marker or the exact upstream
form the apply script now recognises (nightly-20261201 fixed the selection
itself); anything else fails closed. The staging-buffer patch is mandatory
unless the documented escape hatch deliberately drops it.
"""

import importlib.util
import os
import sys

MARKER_DEVICE = "sparkrun: global rank is not a local CUDA device index"
MARKER_BUFFER = "sparkrun: release the device staging buffer once consumed"
UPSTREAM_DEVICE_FIXED = 'device = torch.device("cuda", torch.cuda.current_device())'


def die(msg: str) -> "NoReturn":
    print(f"verify-fastsafetensors-tp2-patch: ERROR: {msg}")
    sys.exit(1)


def main() -> int:
    spec = importlib.util.find_spec("sglang.srt.model_loader.weight_utils")
    if spec is None or not spec.origin:
        die("cannot resolve sglang.srt.model_loader.weight_utils")
    src = open(spec.origin, encoding="utf-8").read()

    if MARKER_DEVICE not in src and src.count(UPSTREAM_DEVICE_FIXED) != 1:
        die(
            "device fix missing after apply: neither the sparkrun marker nor "
            f"the upstream form {UPSTREAM_DEVICE_FIXED!r} is present"
        )

    partial_ok = (
        os.environ.get("SPARKRUN_ALLOW_PARTIAL_FASTSAFETENSORS_PATCH", "") == "1"
    )
    if not partial_ok and MARKER_BUFFER not in src:
        die("staging-buffer release patch missing after apply")

    for line in src.splitlines():
        if "torch.device" in line and "cuda" in line and "rank" not in line:
            print("OK:", line.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
