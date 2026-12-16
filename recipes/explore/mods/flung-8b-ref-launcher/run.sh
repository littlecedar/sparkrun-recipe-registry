#!/bin/bash
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
# Fail-closed gate for the FLUNG 8B NVFP4 reference arm. This mod modifies no
# image file: it proves the reference server is present and that the pinned
# image carries transformers 5.13.0 (the version the checkpoint's config.json
# records) plus compressed-tensors >= 0.15.0, whose pure-torch
# `nvfp4-pack-quantized` decompression the `IteraCompute/flung-8b-NVFP4`
# checkpoint needs, and the remote-code path its `auto_map` needs, then hands
# the serve to the recipe's command.
set -euo pipefail

MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$MOD_DIR/serve.py" ] || { echo "[flung-8b-ref] serve.py missing" >&2; exit 2; }

python3 -c "import transformers, compressed_tensors, fastapi, uvicorn, torch" 2>/dev/null || {
  echo "[flung-8b-ref] the pinned image must carry transformers+compressed_tensors+fastapi+uvicorn+torch" >&2
  exit 2
}

# `FlungModel` and `FlungConfig` are resolved from the checkpoint's own
# `auto_map` (`modeling_flung.py` / `configuration_flung.py`), and the flow
# sampler decodes 128-token blocks inside `generate_chat()`. Both entry points
# are transformers remote-code surfaces, and the NVFP4 checkpoint's quantized
# linears need compressed-tensors' `nvfp4-pack-quantized` support
# (transformers 5.13.0 asks for compressed-tensors >= 0.15.0; the vLLM 0.33.0
# carrier ships 0.17.0), so name the exact plumbing and versions the image
# must provide rather than trusting a tag.
python3 -c "
import compressed_tensors, transformers
from transformers import AutoConfig, AutoModel, AutoTokenizer
from transformers.dynamic_module_utils import get_class_from_dynamic_module
assert transformers.__version__ == '5.13.0', transformers.__version__
ct_version = tuple(int(part) for part in compressed_tensors.__version__.split('.')[:3])
assert ct_version >= (0, 15, 0), compressed_tensors.__version__
print('[flung-8b-ref] transformers', transformers.__version__, 'compressed-tensors', compressed_tensors.__version__)
" 2>/dev/null || {
  echo "[flung-8b-ref] pinned transformers is not 5.13.0 or compressed-tensors is missing/older than 0.15.0; rebuild from Dockerfile.flung-8b-transformers" >&2
  exit 2
}

echo "[flung-8b-ref] reference route: transformers trust_remote_code + compressed-tensors nvfp4-pack-quantized; no pinned engine registers FlungModel"
echo "[flung-8b-ref] gate ok: $MOD_DIR/serve.py"
