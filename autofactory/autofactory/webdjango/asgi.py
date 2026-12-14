"""ASGI entrypoint: Django plus a minimal lifespan wrapper for the daemon loops.

Django 6.1 has no lifespan support, so the wrapper is the one piece of non-stock
transport code. ``application`` stays the loop-free sidecar; ``create_application``
is the in-process daemon entry point (the t10 cutover calls it from ``cli.py``).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Callable

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "autofactory.webdjango.settings")

from django.core.asgi import get_asgi_application

if TYPE_CHECKING:
    from autofactory.api import FactoryAPI
    from autofactory.runtime import FactoryRuntime


class LifespanApp:
    """Dispatch ``lifespan`` scopes to start/stop callbacks; everything else to Django."""

    def __init__(
        self,
        app: Callable[..., Any],
        *,
        startup: Callable[[], Any] | None = None,
        shutdown: Callable[[], Any] | None = None,
    ) -> None:
        self.app = app
        self.startup = startup
        self.shutdown = shutdown

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope["type"] != "lifespan":
            await self.app(scope, receive, send)
            return
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    if self.startup is not None:
                        self.startup()
                except BaseException as exc:
                    await send({"type": "lifespan.startup.failed", "message": repr(exc)})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                try:
                    if self.shutdown is not None:
                        self.shutdown()
                except BaseException as exc:
                    await send({"type": "lifespan.shutdown.failed", "message": repr(exc)})
                    return
                await send({"type": "lifespan.shutdown.complete"})
                return


def create_application(
    *,
    api: "FactoryAPI",
    runtime: "FactoryRuntime | None" = None,
    scheduler_interval_s: float = 0.0,
    probe_interval_s: float = 0.0,
    maintenance_fn: Callable[[], Any] | None = None,
) -> LifespanApp:
    """Configure the Django transport and wire the one set of daemon loops it starts."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "autofactory.webdjango.settings")
    from autofactory.runtime import BackgroundLoops
    from autofactory.webdjango import services

    services.configure(api)
    django_app = get_asgi_application()

    if runtime is not None:
        # The scheduler tick refreshes the board snapshot through this builder.
        runtime.set_board_builder(api.refresh_board_snapshot)
        if maintenance_fn is not None:
            raise ValueError("maintenance_fn is only used when no runtime is given")

        def startup() -> None:
            runtime.start_background_loops(
                scheduler_interval_s=scheduler_interval_s,
                probe_interval_s=probe_interval_s,
            )

        def shutdown() -> None:
            runtime.stop_background_loops()
    else:
        loops = BackgroundLoops(
            scheduler_tick=api.scheduler.tick if api.scheduler is not None else None,
            maintenance_fn=maintenance_fn,
            prober=api._fleet_prober,
            db=api.db,
            scheduler_interval_s=scheduler_interval_s,
            probe_interval_s=probe_interval_s,
            snapshot_fn=api.refresh_board_snapshot,
        )
        startup = loops.start
        shutdown = loops.stop

    return LifespanApp(django_app, startup=startup, shutdown=shutdown)


application = get_asgi_application()
