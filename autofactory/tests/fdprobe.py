"""FD-budget probe: run the daemon's real ASGI app under a low RLIMIT_NOFILE.

Run as ``python -B -m tests.fdprobe [--control]`` from the autofactory project
root. A uvicorn server (single event loop, as in production) serves the Django
app while this process hammers it; the fixed mode asserts that 250 sync API
calls and a round of SSE streams leave the descriptor count and the SQLite
descriptor count flat. ``--control`` disables connection closing to prove the
probe still sees the per-request-thread leak that caused EMFILE.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

RLIMIT = 256
SYNC_STATUS_REQUESTS = 200
SYNC_GRAPH_REQUESTS = 50
SSE_REQUESTS = (
    ("/api/events?once=1", 10),
    ("/board/events/?once=1", 10),
    ("/api/logs/stream?once=1", 5),
)
EMFILE_MARKERS = ("too many open files", "unable to open database file", "emfile")


def _fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return RLIMIT


def _db_fd_count() -> int:
    total = 0
    try:
        names = os.listdir("/proc/self/fd")
    except OSError:
        return -1
    for name in names:
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if "factory.db" in target:
            total += 1
    return total


def _is_emfile(exc: BaseException) -> bool:
    errno = getattr(exc, "errno", None)
    return errno in (23, 24) or "too many open files" in str(exc).lower()


def _get(base: str, path: str, *, allow_500: bool = False) -> tuple[bool, bool]:
    """Return (ok, emfile_seen) for one HTTP GET."""
    try:
        with urllib.request.urlopen(base + path, timeout=15) as response:
            response.read()
        return True, False
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace").lower()
        if any(marker in body for marker in EMFILE_MARKERS):
            return False, True
        if allow_500 and exc.code >= 500:
            return False, True  # the server is out of descriptors; its 500 page is generic
        raise RuntimeError(f"{path}: HTTP {exc.code}: {body[:200]}") from exc
    except (OSError, sqlite3.OperationalError) as exc:
        if _is_emfile(exc):
            return False, True
        raise


def _pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--control", action="store_true")
    args = parser.parse_args(argv)

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(RLIMIT, soft), min(RLIMIT, hard)))

    tmp = Path(tempfile.mkdtemp(prefix="af-fdprobe-"))
    factory_db = tmp / "factory.db"
    os.environ["AUTOFACTORY_FACTORY_DB"] = str(factory_db)
    os.environ["AUTOFACTORY_ADMIN_DB"] = str(tmp / "admin.db")
    os.environ["DJANGO_SETTINGS_MODULE"] = "autofactory.webdjango.settings"

    from autofactory.api import FactoryAPI
    from autofactory.db import FactoryDB

    db = FactoryDB(factory_db)
    db.initialize()

    import uvicorn

    from autofactory.webdjango.asgi import create_application

    app = create_application(api=FactoryAPI(db))
    if args.control:
        FactoryDB.close_thread_connection = lambda self: None  # type: ignore[method-assign]

    port = _pick_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_config=None,
            log_level="error",
            access_log=False,
            lifespan="on",
            timeout_graceful_shutdown=2,
        )
    )
    thread = threading.Thread(target=server.run, name="fdprobe-uvicorn", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not server.started:
        raise RuntimeError("uvicorn did not start within 15s")
    base = f"http://127.0.0.1:{port}"

    ok = 0
    total = 0
    emfile = False
    for _ in range(3):
        fine, hit = _get(base, "/api/status", allow_500=args.control)
        ok += int(fine)
        total += 1
        emfile = emfile or hit
    baseline = _fd_count()
    db_before_sse = _db_fd_count()

    for _ in range(SYNC_STATUS_REQUESTS):
        if emfile:
            break
        fine, hit = _get(base, "/api/status", allow_500=args.control)
        ok += int(fine)
        total += 1
        emfile = emfile or hit
    for _ in range(SYNC_GRAPH_REQUESTS):
        if emfile:
            break
        fine, hit = _get(base, "/api/graph", allow_500=args.control)
        ok += int(fine)
        total += 1
        emfile = emfile or hit

    if not emfile:
        for path, count in SSE_REQUESTS:
            for _ in range(count):
                fine, hit = _get(base, path, allow_500=args.control)
                ok += int(fine)
                total += 1
                emfile = emfile or hit
                if emfile:
                    break

    # Fixed-mode workers close on a dedicated thread; give them a beat to run.
    time.sleep(0.5)
    after = _fd_count()
    db_after_sse = _db_fd_count()
    payload = {
        "mode": "control" if args.control else "fixed",
        "baseline": baseline,
        "after": after,
        "delta": after - baseline,
        "db_fds_before_sse": db_before_sse,
        "db_fds_after_sse": db_after_sse,
        "emfile_seen": emfile,
        "requests_ok": ok,
        "requests_total": total,
    }
    server.should_exit = True
    thread.join(timeout=10)
    print(json.dumps(payload))
    if args.control:
        return 0 if emfile or payload["delta"] > 40 else 4
    steady = not emfile and payload["delta"] <= 8 and db_after_sse <= db_before_sse
    return 0 if steady else 3


if __name__ == "__main__":
    sys.exit(main())
