"""The in-process ``FactoryAPI`` shared by the transport views and their SSE streams."""

from __future__ import annotations

from autofactory.api import FactoryAPI

_api: FactoryAPI | None = None


def configure(api: FactoryAPI) -> None:
    global _api
    _api = api


def reset() -> None:
    global _api
    _api = None


def get_api() -> FactoryAPI:
    if _api is None:
        raise RuntimeError("autofactory Django services are not configured")
    return _api
