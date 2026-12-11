"""Django settings for the optional autofactory admin sidecar.

``factory.db`` is read through the ``factory`` alias opened with
``PRAGMA query_only = ON``; Django's own tables live in a separate ``admin.db``.
The module fails closed when ``factory.db`` is missing so SQLite can never
create an empty database in its place.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from autofactory.config import default_config_dir, load_app_config

BASE_DIR = Path(__file__).resolve().parent.parent


def _resolve_paths() -> tuple[Path, Path]:
    env_factory = os.environ.get("AUTOFACTORY_FACTORY_DB", "").strip()
    env_admin = os.environ.get("AUTOFACTORY_ADMIN_DB", "").strip()
    if env_factory:
        factory_db = Path(env_factory).expanduser()
    else:
        config = load_app_config(default_config_dir() / "config.toml")
        factory_db = config.paths.db_path
    if not factory_db.is_file():
        raise ImproperlyConfigured(
            f"autofactory admin: factory.db not found at {factory_db}; "
            "the admin sidecar never creates it (check paths.state_dir in "
            "config.toml or set AUTOFACTORY_FACTORY_DB)"
        )
    admin_db = Path(env_admin).expanduser() if env_admin else factory_db.parent / "admin.db"
    return factory_db.resolve(), admin_db.resolve()


def _secret_key(state_dir: Path) -> str:
    env_secret = os.environ.get("AUTOFACTORY_ADMIN_SECRET", "").strip()
    if env_secret:
        return env_secret
    secret_path = state_dir / "admin.secret"
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return secret_path.read_text(encoding="utf-8").strip()
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(secrets.token_urlsafe(48) + "\n")
    return secret_path.read_text(encoding="utf-8").strip()


FACTORY_DB_PATH, ADMIN_DB_PATH = _resolve_paths()


def _logs_daemon_url() -> str:
    env = os.environ.get("AUTOFACTORY_LOGS_URL", "").strip()
    if env:
        return env.rstrip("/")
    try:
        config = load_app_config(default_config_dir() / "config.toml")
    except Exception:  # noqa: BLE001 - the daemon tolerates a missing optional service
        return ""
    host = config.logs.host
    if host in {"127.0.0.1", "localhost"}:
        host = "127.0.0.1"
    elif ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{config.logs.port}"


LOGS_DAEMON_URL = _logs_daemon_url()

SECRET_KEY = _secret_key(ADMIN_DB_PATH.parent)
DEBUG = False
# `cli.py serve` derives this from the bind host; the sidecar default stays loopback-only.
ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get("AUTOFACTORY_ALLOWED_HOSTS", "127.0.0.1").split(",")
    if host.strip()
]

INSTALLED_APPS = [
    "autofactory.webdjango.apps.WebdjangoConfig",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "autofactory.webdjango.views.BoardBuildMiddleware",
    "autofactory.webdjango.views.BoardControlUrlGuardMiddleware",
    "autofactory.webdjango.views.ThreadDBCloseMiddleware",
    # WhiteNoise returns blocking FileResponses; wrap them before the ASGI handler
    # maps a sync iterator and warns. Must sit outside WhiteNoise (before it here).
    "autofactory.webdjango.views.AsyncStreamingMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "autofactory.webdjango.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "autofactory.webdjango.views.board_build_context",
            ],
        },
    },
]

ASGI_APPLICATION = "autofactory.webdjango.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(ADMIN_DB_PATH),
    },
    "factory": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(FACTORY_DB_PATH),
        "OPTIONS": {"timeout": 20, "init_command": "PRAGMA query_only = ON;"},
    },
}

DATABASE_ROUTERS = ["autofactory.webdjango.apps.FactoryRouter"]

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "web" / "static"]
# Serve admin and web/static straight from the finders: no collectstatic step.
WHITENOISE_USE_FINDERS = True
# The daemon outlives a source edit: a cached StaticFile keeps the old
# Content-Length and the browser refuses the module (ERR_CONTENT_LENGTH_MISMATCH).
# Re-stat each request so a deployed board-dagr.js/app.css is served whole.
WHITENOISE_AUTOREFRESH = True

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
