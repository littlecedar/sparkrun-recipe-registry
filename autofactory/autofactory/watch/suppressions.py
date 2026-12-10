"""Operator acknowledgements: a finding key silenced until an expiry.

A suppression is not the automatic pause accounting. It is a human saying "I
know, stop raising this pair" and it lives in ``<state_dir>/watch-suppressions.json``
as a map keyed by the finding key (``sha1(detector|subject|signature)[:12]``) to
``{until, reason, actor, added_at}``.  The file is read-only for the pass (which
only prunes expired entries) and edited by ``autofactory watch suppress``; a
missing, empty or unparsable file means no suppressions, logged, never raised.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)
SUPPRESSIONS_FILE_NAME = "watch-suppressions.json"
MAX_DAYS = 365


def suppressions_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / SUPPRESSIONS_FILE_NAME


def _epoch(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def load(path: Path | str) -> dict[str, dict[str, Any]]:
    """The suppression map; an unreadable or malformed file is no suppressions."""
    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        LOGGER.warning("watch suppressions unreadable at %s: %s", target, exc)
        return {}
    if not isinstance(payload, dict):
        LOGGER.warning("watch suppressions at %s is not a JSON object", target)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, entry in payload.items():
        if not isinstance(entry, dict) or not _epoch(entry.get("until")):
            LOGGER.warning("watch suppressions: dropping malformed entry %s", key)
            continue
        out[str(key)] = {
            "until": str(entry.get("until")),
            "reason": str(entry.get("reason") or ""),
            "actor": str(entry.get("actor") or ""),
            "added_at": str(entry.get("added_at") or ""),
        }
    return out


def active(entries: dict[str, dict[str, Any]], now: float) -> set[str]:
    return {key for key, entry in entries.items() if _epoch(entry.get("until")) > now}


def prune(path: Path | str, entries: dict[str, dict[str, Any]], now: float) -> list[str]:
    """Drop expired entries, write once when anything went; never auto-extends."""
    expired = [key for key in entries if _epoch(entries[key].get("until")) <= now]
    if expired:
        kept = {key: entry for key, entry in entries.items() if key not in expired}
        atomic_write(path, kept)
        LOGGER.warning(
            "watch suppressions: dropped %d expired entr%s (%s)",
            len(expired), "y" if len(expired) == 1 else "ies", ", ".join(sorted(expired)),
        )
    return expired


def atomic_write(
    path: Path | str,
    payload: dict[str, Any],
    *,
    replace: Callable[[str, str], None] = os.replace,
) -> None:
    """Write atomically with mode 600; a failed write leaves the old file intact."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp, 0o600)
        replace(tmp, str(target))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def suppress(
    path: Path | str,
    key: str,
    *,
    days: int = 7,
    reason: str,
    actor: str = "operator",
    now: float | None = None,
) -> dict[str, Any]:
    clean = str(key).strip()
    if not clean:
        raise ValueError("suppression key must be non-empty")
    span = max(1, min(int(days), MAX_DAYS))
    clock = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    entries = load(path)
    moment = _iso(clock + span * 86400)
    entries[clean] = {
        "until": moment,
        "reason": str(reason or "").strip(),
        "actor": str(actor or "operator"),
        "added_at": str(entries.get(clean, {}).get("added_at") or _iso(clock)),
    }
    atomic_write(path, entries)
    return entries[clean]


def unsuppress(path: Path | str, key: str) -> bool:
    entries = load(path)
    if str(key) not in entries:
        return False
    removed = entries.pop(str(key))
    atomic_write(path, entries)
    LOGGER.warning("watch suppression removed for %s (%s)", key, removed.get("reason", ""))
    return True
