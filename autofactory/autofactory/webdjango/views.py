"""Index redirect and the ``/healthz`` probe backed by ``FactoryAPI``."""

from __future__ import annotations

import functools
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import JsonResponse
from django.shortcuts import redirect

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB


@functools.lru_cache(maxsize=1)
def get_factory_api() -> FactoryAPI:
    """One in-process API over the real factory database (read connections only)."""
    path = Path(settings.FACTORY_DB_PATH)
    if not path.is_file():
        raise ImproperlyConfigured(f"factory.db not found at {path}")
    return FactoryAPI(FactoryDB(path))


def index(request):
    return redirect("admin:index")


def healthz(request):
    resp = get_factory_api().handle("GET", "/api/status")
    return JsonResponse(resp.body, status=resp.status)
