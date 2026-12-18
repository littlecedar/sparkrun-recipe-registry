#!/bin/bash
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
# Fail-closed gate for the FLUNG 8B reference arm. This mod modifies no image
# file: it proves the reference server is present and that the pinned image
# carries transformers 5.13.0 — the version that saved this checkpoint — and
# the remote-code path its `auto_map` needs, then hands the serve to the
# recipe's command.
set -euo pipefail

MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$MOD_DIR/serve.py" ] || { echo "[flung-8b-ref] serve.py missing" >&2; exit 2; }

python3 -c "import transformers, fastapi, uvicorn, torch" 2>/dev/null || {
  echo "[flung-8b-ref] the pinned image must carry transformers+fastapi+uvicorn+torch" >&2
  exit 2
}

# The MXFP4 checkpoint declares `quantization_config.quant_method:
# compressed-tensors` with format `mxfp4-pack-quantized`. transformers 5.13.0
# requires compressed-tensors>=0.15.0 for that loader, and the vLLM 0.33.0
# carrier pins 0.17.0. Fail closed here rather than deep inside
# AutoModel.from_pretrained if a future carrier drops it.
python3 -c "
from compressed_tensors.compressors import ModelCompressor
from compressed_tensors.quantization import apply_quantization_config
" 2>/dev/null || {
  echo "[flung-8b-ref] the pinned image must carry compressed-tensors>=0.15.0 for mxfp4-pack-quantized" >&2
  exit 2
}

# `FlungModel` and `FlungConfig` are resolved from the checkpoint's own
# `auto_map` (`modeling_flung.py` / `configuration_flung.py`), and the flow
# sampler decodes 128-token blocks inside `generate_chat()`. Both entry points
# are transformers remote-code surfaces, so name the exact plumbing and the
# exact version the image must provide rather than trusting a tag.
python3 -c "
import transformers
from transformers import AutoConfig, AutoModel, AutoTokenizer
from transformers.dynamic_module_utils import get_class_from_dynamic_module
assert transformers.__version__ == '5.13.0', transformers.__version__
print('[flung-8b-ref] transformers', transformers.__version__)
" 2>/dev/null || {
  echo "[flung-8b-ref] pinned transformers is not 5.13.0 (the checkpoint's saved version); rebuild from Dockerfile.flung-8b-transformers" >&2
  exit 2
}

echo "[flung-8b-ref] reference route: transformers trust_remote_code; no pinned engine registers FlungModel"
echo "[flung-8b-ref] gate ok: $MOD_DIR/serve.py"
