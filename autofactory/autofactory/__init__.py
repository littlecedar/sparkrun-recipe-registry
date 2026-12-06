"""Greenfield automated research and production factory for sparkrun recipes."""

import tomllib
from pathlib import Path

__all__ = ["__version__"]

_root = Path(__file__).resolve().parent.parent
__version__ = tomllib.loads((_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
