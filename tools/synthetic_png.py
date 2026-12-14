"""Root-path wrapper for the synthetic PNG fixture.

The implementation lives in ``plugins/tools/synthetic_png.py`` beside the
pooling instrument, because a managed ``sparkrun plugins add`` payload copies
only ``plugins/`` and the instrument loads this fixture by sibling path.  This
path stays for ``tools/vl-arm-probe.py``, the tests and the docs; importing it
re-exports the implementation, and running it executes the same self-check::

    python3 tools/synthetic_png.py     # self-check, offline, stdlib only
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_IMPL_PATH = Path(__file__).resolve().parent.parent / "plugins" / "tools" / "synthetic_png.py"


def _load_impl():
    if not _IMPL_PATH.is_file():
        raise SystemExit(f"synthetic_png implementation is missing: {_IMPL_PATH}")
    spec = importlib.util.spec_from_file_location("_synthetic_png_impl", _IMPL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    import runpy

    runpy.run_path(str(_IMPL_PATH), run_name="__main__")
else:
    _impl = _load_impl()
    globals().update({name: value for name, value in vars(_impl).items() if not name.startswith("__")})
