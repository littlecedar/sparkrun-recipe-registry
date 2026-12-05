"""ASGI entrypoint served by uvicorn on 127.0.0.1:8421."""

from __future__ import annotations

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "autofactory.webdjango.settings")

application = get_asgi_application()
