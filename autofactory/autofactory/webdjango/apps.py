"""App config and database router for the admin sidecar."""

from __future__ import annotations

from django.apps import AppConfig


class WebdjangoConfig(AppConfig):
    name = "autofactory.webdjango"
    verbose_name = "Autofactory admin"
    default_auto_field = "django.db.models.BigAutoField"


class FactoryRouter:
    """Send webdjango models to ``factory.db`` and refuse to migrate it.

    The only writes to ``factory.db`` go through ``FactoryAPI``; the alias is
    additionally opened query-only, so an accidental ORM write fails at SQLite.
    """

    def db_for_read(self, model, **hints):
        return "factory" if model._meta.app_label == "webdjango" else None

    db_for_write = db_for_read

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if db == "factory":
            return False
        return None
