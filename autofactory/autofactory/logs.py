"""Daemon log plumbing: file logging setup, bounded tail, and an incremental follower."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys

TAIL_BYTES = 256 * 1024
MAX_LINES = 5000
LOG_FILENAME = "autofactoryd.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s"


def log_path_for_logs_dir(logs_dir: Path) -> Path:
    return logs_dir / LOG_FILENAME


def configure_logging(path: Path, *, level: str = "INFO") -> logging.Logger:
    """Attach a rotating file handler and stderr handler to the ``autofactory`` logger."""
    logger = logging.getLogger("autofactory")
    if logger.handlers:
        return logger
    logger.setLevel(level)
    logger.propagate = False
    formatter = logging.Formatter(LOG_FORMAT)
    path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger


def _read_tail_bytes(path: Path) -> bytes:
    with path.open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        handle.seek(max(0, size - TAIL_BYTES))
        return handle.read()


def read_tail_bytes(path: Path | None, max_bytes: int) -> bytes:
    """Return at most the last ``max_bytes`` without loading a huge file."""
    if path is None or max_bytes <= 0:
        return b""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read()
    except OSError:
        return b""


def read_tail(path: Path | None, max_lines: int) -> list[str]:
    """Return at most ``max_lines`` trailing lines from ``path`` without loading a huge file."""
    if path is None or max_lines <= 0:
        return []
    try:
        raw = _read_tail_bytes(path)
    except OSError:
        return []
    return raw.decode("utf-8", errors="replace").splitlines()[-max_lines:]


def tail_capped(text: str, *, max_lines: int = 100, max_chars: int = 8000) -> str:
    """Keep the TRAILING part of ``text`` within caps, marked when trimmed.

    A recorded failure detail must keep the final exception and its frames — a
    head cap hides the cause — so trimming drops from the front and prepends a
    marker saying so.
    """
    if not text:
        return ""
    trimmed = False
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        trimmed = True
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[-max_chars:]
        trimmed = True
    if not trimmed:
        return body
    return f"…[tail: earlier failure output trimmed]\n{body}"


class LogFollower:
    """Track appended lines in one file; handles truncation and rotation by resetting."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._offset = 0
        self._inode: int | None = None
        self._pending = ""
        if path is not None:
            try:
                stat = path.stat()
            except OSError:
                return
            self._offset = stat.st_size
            self._inode = stat.st_ino

    def start(self, max_lines: int) -> list[str]:
        """Return the current tail and set the read offset to the end of that read."""
        if self.path is None:
            return []
        try:
            with self.path.open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - TAIL_BYTES))
                raw = handle.read()
                self._offset = handle.tell()
                self._inode = _fileno_inode(handle)
        except OSError:
            return []
        self._pending = ""
        return raw.decode("utf-8", errors="replace").splitlines()[-max_lines:]

    def poll(self) -> list[str]:
        """Return complete lines appended since the last call."""
        if self.path is None:
            return []
        try:
            stat = self.path.stat()
        except OSError:
            return []
        if stat.st_ino != self._inode or stat.st_size < self._offset:
            self._offset = 0
            self._inode = stat.st_ino
            self._pending = ""
        if stat.st_size == self._offset:
            return []
        try:
            with self.path.open("rb") as handle:
                handle.seek(self._offset)
                raw = handle.read()
        except OSError:
            return []
        self._offset += len(raw)
        chunk = self._pending + raw.decode("utf-8", errors="replace")
        *lines, self._pending = chunk.split("\n")
        return lines


def _fileno_inode(handle) -> int | None:  # noqa: ANN001 - file object from Path.open
    try:
        import os

        return os.fstat(handle.fileno()).st_ino
    except OSError:
        return None
