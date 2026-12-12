"""Root-path wrapper for the pooling instrument.

The implementation lives in ``plugins/tools/pooling-bench.py`` so that a managed
``sparkrun plugins add`` payload (which copies only ``plugins/``) ships it next to
``pooling_bench_framework.py``, which resolves it package-first.  This path is
kept because the docs, the CI shard roster, ``tools/vl-arm-probe.py`` and the
tests quote it; it re-exports the implementation unchanged.

Run it exactly as before::

    python3 tools/pooling-bench.py embed --base-url http://host:8010/v1 ...
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_IMPL_PATH = Path(__file__).resolve().parent.parent / "plugins" / "tools" / "pooling-bench.py"


def _load_impl():
    if not _IMPL_PATH.is_file():
        raise SystemExit(f"pooling-bench implementation is missing: {_IMPL_PATH}")
    spec = importlib.util.spec_from_file_location("_pooling_bench_impl", _IMPL_PATH)
    module = importlib.util.module_from_spec(spec)
    # Register before exec: the module's dataclass annotations are strings
    # (``from __future__ import annotations``) and dataclasses resolves them
    # through ``sys.modules[cls.__module__]``.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_impl = _load_impl()
globals().update({name: value for name, value in vars(_impl).items() if not name.startswith("__")})

if __name__ == "__main__":
    sys.exit(_impl.main())
