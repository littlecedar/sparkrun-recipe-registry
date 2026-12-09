"""One-time read-only importer from legacy ``mad-science/queue.json`` into SQLite ``factory.db``.

Strictly read-only on the source JSON file. Filters out closed/done/dropped rows
and recursive ``ask-permit-park-*`` noise so only genuine open/backlogged work
items and their dependency edges enter the new state store.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemSource, ItemStatus, Stage, Track


_SKIP_STATES = frozenset({"done", "dropped", "retired", "closed", "cancelled", "canceled"})
_STAGE_MAP: dict[str, tuple[Track, Stage, ItemStatus]] = {
    "backlogged": (Track.SUPPORT, Stage.BACKLOG, ItemStatus.QUEUED),
    "researching": (Track.SUPPORT, Stage.RESEARCHING, ItemStatus.QUEUED),
    "authoring": (Track.SUPPORT, Stage.AUTHORING, ItemStatus.QUEUED),
    "queued": (Track.PRODUCTION, Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
    "scheduled": (Track.PRODUCTION, Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
    "running": (Track.PRODUCTION, Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
    "blocked": (Track.PRODUCTION, Stage.FIT_ASSESSMENT, ItemStatus.QUEUED),
    "parked": (Track.PRODUCTION, Stage.FIT_ASSESSMENT, ItemStatus.PARKED),
    "parking": (Track.PRODUCTION, Stage.FIT_ASSESSMENT, ItemStatus.PARKED),
}


def _is_recursive_ask_noise(row: dict[str, Any]) -> bool:
    rid = str(row.get("id") or "").lower()
    state = str(row.get("state") or "").lower()
    if state == "ask":
        return True
    if rid.startswith("ask-") or "ask-permit-park" in rid:
        return True
    return False


def _infer_kind(row: dict[str, Any]) -> ItemKind:
    rid = str(row.get("id") or "").lower()
    if rid.startswith("repin-"):
        return ItemKind.REPIN
    raw_kind = str(row.get("kind") or "").lower()
    if raw_kind in {"model", "runtime", "combo", "repin", "maintenance"}:
        return ItemKind(raw_kind)
    return ItemKind.MODEL


def _infer_source(row: dict[str, Any]) -> ItemSource:
    rid = str(row.get("id") or "").lower()
    if _infer_kind(row) is ItemKind.REPIN or rid.startswith(("repin-", "pin-")):
        return ItemSource.MAINTENANCE
    return ItemSource.OPERATOR


_CAPACITY_NODES = {"single": 1, "pair": 2, "quartet": 4}


def _normalize_node_cost(val: Any) -> int:
    capacity = str(val).strip().lower()
    if capacity in _CAPACITY_NODES:
        return _CAPACITY_NODES[capacity]
    try:
        n = int(val)
    except (TypeError, ValueError):
        return 1
    return max(1, min(n, 6))


def import_legacy_queue(
    queue_json_path: Path,
    db_path: Path | str,
    *,
    dry_run: bool = False,
    actor: str = "legacy-import",
) -> dict[str, Any]:
    """Read ``mad-science/queue.json`` read-only and import open rows + dependency edges."""
    if not queue_json_path.is_file():
        raise FileNotFoundError(f"legacy queue file not found: {queue_json_path}")

    raw = json.loads(queue_json_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        rows = raw.get("items") or raw.get("tasks") or raw.get("rows") or []
    elif isinstance(raw, list):
        rows = raw
    else:
        raise ValueError("legacy queue.json must be a JSON object or list")

    to_import: list[dict[str, Any]] = []
    skipped_closed = 0
    skipped_asks = 0
    skipped_existing = 0

    for row in rows:
        if not isinstance(row, dict):
            continue
        state = str(row.get("state") or "backlogged").strip().lower()
        if state in _SKIP_STATES:
            skipped_closed += 1
            continue
        if _is_recursive_ask_noise(row):
            skipped_asks += 1
            continue
        rid = str(row.get("id") or "").strip()
        if not rid:
            continue
        to_import.append(row)

    imported_ids: list[str] = []
    edges_added = 0
    edges_skipped = 0

    if not dry_run:
        db = FactoryDB(db_path)
        db.initialize()
        try:
            existing_ids = {it.id for it in db.list_items(include_dismissed=True)}
            for row in to_import:
                rid = str(row["id"]).strip()
                if rid in existing_ids:
                    skipped_existing += 1
                    continue
                state = str(row.get("state") or "backlogged").strip().lower()
                track, stage, status = _STAGE_MAP.get(
                    state, (Track.PRODUCTION, Stage.FIT_ASSESSMENT, ItemStatus.QUEUED)
                )
                node_cost = _normalize_node_cost(row.get("tp") or row.get("nodes") or row.get("node_cost") or 1)
                est = row.get("estimate_h") or 1.0
                try:
                    est_f = max(0.1, float(est))
                except (TypeError, ValueError):
                    est_f = 1.0
                recipe = str(row.get("artifact") or row.get("recipe") or row.get("recipe_path") or "").strip()
                if (
                    track is Track.PRODUCTION
                    and stage is Stage.PERFORMANCE_ASSESSMENT
                    and not recipe
                ):
                    stage = Stage.PRE_PRODUCTION
                db.create_item(
                    item_id=rid,
                    kind=_infer_kind(row),
                    title=str(row.get("title") or rid).strip(),
                    model_repo=str(row.get("model") or row.get("model_repo") or "").strip(),
                    model_revision=str(row.get("model_revision") or "").strip(),
                    runtime_name=str(row.get("runtime") or "").strip(),
                    target_lane=str(row.get("lane") or row.get("target_lane") or "").strip(),
                    recipe_path=recipe,
                    node_cost=node_cost,
                    tp=node_cost,
                    pp=1,
                    memory_risky=(node_cost >= 4) or bool(row.get("memory_risky", False)),
                    priority_tier=int(row.get("priority_tier") or 10),
                    estimate_h=est_f,
                    track=track,
                    stage=stage,
                    status=status,
                    source=_infer_source(row),
                    spec={"legacy_state": state, "legacy_notes": str(row.get("notes") or "")[:500]},
                    actor=actor,
                )
                imported_ids.append(rid)
                existing_ids.add(rid)

            # Second pass: dependency edges between imported/existing items (cycle-safe).
            for row in to_import:
                rid = str(row["id"]).strip()
                for blocker in row.get("blocked_by") or []:
                    b_id = str(blocker).strip()
                    if not b_id or b_id == rid or b_id not in existing_ids or rid not in existing_ids:
                        edges_skipped += 1
                        continue
                    try:
                        db.add_dependency(b_id, rid, actor=actor)
                        edges_added += 1
                    except Exception:
                        edges_skipped += 1
                for blocked in row.get("blocks") or []:
                    t_id = str(blocked).strip()
                    if not t_id or t_id == rid or t_id not in existing_ids or rid not in existing_ids:
                        edges_skipped += 1
                        continue
                    try:
                        db.add_dependency(rid, t_id, actor=actor)
                        edges_added += 1
                    except Exception:
                        edges_skipped += 1
        finally:
            db.close()
    else:
        imported_ids = [str(r["id"]).strip() for r in to_import]

    return {
        "source": str(queue_json_path),
        "db": str(db_path),
        "dry_run": dry_run,
        "imported_count": len(imported_ids),
        "imported_ids": imported_ids,
        "skipped_closed": skipped_closed,
        "skipped_asks": skipped_asks,
        "skipped_existing": skipped_existing,
        "edges_added": edges_added,
        "edges_skipped": edges_skipped,
    }
