"""Cheap process-local file-descriptor telemetry for the daemon."""

from __future__ import annotations

import os
import resource


def open_fd_count() -> int:
    """Count this process's open descriptors, or -1 where /proc is unavailable."""
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


def fd_soft_limit() -> int:
    """Return RLIMIT_NOFILE's soft limit, or -1 when it cannot be read."""
    try:
        return int(resource.getrlimit(resource.RLIMIT_NOFILE)[0])
    except (OSError, ValueError):
        return -1


def fd_snapshot() -> dict[str, int]:
    return {"open_fds": open_fd_count(), "fd_soft_limit": fd_soft_limit()}
