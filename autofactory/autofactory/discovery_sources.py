"""Operator-curated Discovery sources: URLs and search terms mined by every sweep.

The list lives in ``<state_dir>/discovery-sources.json``, a hand-editable JSON
document (``{"version": 1, "sources": [...]}``) read fresh on every request and
sweep. Writes are atomic (tmp + replace) and refuse to run over a malformed
file, so a typo surfaces as an error instead of silently erasing the operator's
leads.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import Any
from urllib.parse import urlsplit, urlunsplit
import uuid

from .models import NotFoundError, utc_now_iso

DISCOVERY_SOURCES_FILE_NAME = "discovery-sources.json"
DISCOVERY_SOURCES_VERSION = 1
MAX_SOURCES = 50
MAX_URL_LENGTH = 500
MAX_QUERY_LENGTH = 200
KIND_URL = "url"
KIND_QUERY = "query"
KINDS = (KIND_URL, KIND_QUERY)

_LOCK = threading.Lock()


class DiscoverySourcesError(ValueError):
    """The sources document is malformed or the requested change is invalid."""


def normalize_source(kind: str, value: str) -> tuple[str, str]:
    """Validate one lead and return its ``(kind, normalized value)`` pair."""
    kind = str(kind or "").strip().lower()
    if kind not in KINDS:
        raise DiscoverySourcesError("kind must be 'url' or 'query'")
    raw = str(value or "").strip()
    if kind == KIND_URL:
        if len(raw) > MAX_URL_LENGTH:
            raise DiscoverySourcesError(f"URL must be at most {MAX_URL_LENGTH} characters")
        try:
            parts = urlsplit(raw)
        except ValueError as exc:
            raise DiscoverySourcesError(f"not a usable URL: {exc}") from exc
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
            raise DiscoverySourcesError("URL must be an absolute http(s) address")
        return kind, urlunsplit(
            (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, parts.fragment)
        )
    collapsed = " ".join(raw.split())
    if not collapsed:
        raise DiscoverySourcesError("search term must be non-empty")
    if len(collapsed) > MAX_QUERY_LENGTH:
        raise DiscoverySourcesError(
            f"search term must be at most {MAX_QUERY_LENGTH} characters"
        )
    return kind, collapsed


def _dedupe_key(kind: str, value: str) -> tuple[str, str]:
    return kind, value.casefold()


def read_document(path: Path) -> dict[str, Any]:
    """Load and fully validate the document; a missing file is an empty list."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": DISCOVERY_SOURCES_VERSION, "sources": []}
    except OSError as exc:
        raise DiscoverySourcesError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise DiscoverySourcesError(f"{path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise DiscoverySourcesError(f"{path.name}: top level must be a JSON object")
    if data.get("version") != DISCOVERY_SOURCES_VERSION:
        raise DiscoverySourcesError(
            f"{path.name}: unsupported version {data.get('version')!r}"
        )
    rows = data.get("sources")
    if not isinstance(rows, list):
        raise DiscoverySourcesError(f"{path.name}: 'sources' must be a list")
    if len(rows) > MAX_SOURCES:
        raise DiscoverySourcesError(
            f"{path.name}: {len(rows)} sources exceeds the {MAX_SOURCES} entry cap"
        )
    sources: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    seen_ids: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise DiscoverySourcesError(f"{path.name}: source {index} must be an object")
        source_id = str(row.get("id") or "").strip()
        if not source_id or source_id in seen_ids:
            raise DiscoverySourcesError(
                f"{path.name}: source {index} needs a unique non-empty 'id'"
            )
        seen_ids.add(source_id)
        try:
            kind, value = normalize_source(row.get("kind"), row.get("value"))
        except DiscoverySourcesError as exc:
            raise DiscoverySourcesError(f"{path.name}: source {index}: {exc}") from exc
        key = _dedupe_key(kind, value)
        if key in seen:
            raise DiscoverySourcesError(
                f"{path.name}: source {index} duplicates {value!r}"
            )
        seen.add(key)
        sources.append(
            {
                "id": source_id,
                "kind": kind,
                "value": value,
                "added_at": str(row.get("added_at") or ""),
                "added_by": str(row.get("added_by") or ""),
            }
        )
    return {"version": DISCOVERY_SOURCES_VERSION, "sources": sources}


def load_sources(path: Path) -> list[dict[str, Any]]:
    """The leads a sweep must mine; raises :class:`DiscoverySourcesError` if unreadable."""
    return read_document(path)["sources"]


def describe(path: Path) -> dict[str, Any]:
    """The operator surface: the file, its error (if any), and the parsed entries."""
    try:
        document = read_document(path)
    except DiscoverySourcesError as exc:
        return {"file": str(path), "file_error": str(exc), "sources": []}
    return {"file": str(path), "file_error": None, "sources": document["sources"]}


def add_source(
    db: Any, path: Path, kind: str, value: str, *, actor: str = "operator"
) -> dict[str, Any]:
    """Append one validated lead and audit it; never rewrites a malformed file."""
    kind, value = normalize_source(kind, value)
    with _LOCK:
        rows = read_document(path)["sources"]
        key = _dedupe_key(kind, value)
        if any(_dedupe_key(row["kind"], row["value"]) == key for row in rows):
            raise DiscoverySourcesError(f"{kind} source already listed: {value}")
        if len(rows) >= MAX_SOURCES:
            raise DiscoverySourcesError(
                f"source list is full ({MAX_SOURCES} entries); remove one first"
            )
        record = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "value": value,
            "added_at": utc_now_iso(),
            "added_by": actor,
        }
        _write_document(path, [*rows, record])
    _audit(db, record, action="added", actor=actor)
    return record


def remove_source(
    db: Any, path: Path, source_id: str, *, actor: str = "operator"
) -> dict[str, Any]:
    """Drop one lead by id and audit it; an unknown id is a :class:`NotFoundError`."""
    target = str(source_id or "").strip()
    if not target:
        raise DiscoverySourcesError("source id is required")
    with _LOCK:
        rows = read_document(path)["sources"]
        match = next((row for row in rows if row["id"] == target), None)
        if match is None:
            raise NotFoundError(f"unknown discovery source: {target!r}")
        _write_document(path, [row for row in rows if row["id"] != target])
    _audit(db, match, action="removed", actor=actor)
    return match


def _write_document(path: Path, sources: list[dict[str, Any]]) -> None:
    text = json.dumps(
        {"version": DISCOVERY_SOURCES_VERSION, "sources": sources}, indent=2
    ) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _audit(db: Any, record: dict[str, Any], *, action: str, actor: str) -> None:
    db.append_event(
        "discovery",
        record["id"],
        "discovery.sources_updated",
        actor=actor,
        payload={"action": action, "kind": record["kind"], "value": record["value"]},
    )
