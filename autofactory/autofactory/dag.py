"""DAG completeness: every live item sits on a source->item->drain path and has a next action.

Terminal items (``done``/``retired``) are absent from the board graph by design, so
placement checks only non-terminal items. Placement is a repair, not a display
state. Every live item gets a deterministic source (from its own ``source``, else
its track, else ``unknown``) and a drain edge when the dependency graph does not
already carry it there. A row that still cannot be placed is a health error for
the operator to repair, never a resting list.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Mapping

from autofactory.models import (
    TERMINAL_STAGES,
    TRACK_TRANSITIONS,
    GateStatus,
    ItemStatus,
)

DRAIN_ID = "drain:shipped"
TERMINAL_VALUES = frozenset(stage.value for stage in TERMINAL_STAGES)


def _is_terminal(node: Mapping[str, Any]) -> bool:
    stage = node.get("stage")
    return getattr(stage, "value", stage) in TERMINAL_VALUES


# What an operator or the scheduler can do to an item in each non-terminal status.
STATUS_ACTIONS: dict[ItemStatus, str] = {
    ItemStatus.QUEUED: "dispatch",
    ItemStatus.RUNNING: "wait_for_stage",
    ItemStatus.AWAITING_APPROVAL: "retry",
    ItemStatus.BLOCKED: "retry",
    ItemStatus.PARKED: "retry",
    ItemStatus.TROUBLESHOOTING: "stop_troubleshooting",
    ItemStatus.AWAITING_MERGE: "wait_for_merge",
}


def next_actions(item: Any, gates: Iterable[Any] = ()) -> list[str]:
    """Every legal way out of an item's current state, in operator terms."""
    live = [
        gate
        for gate in gates
        if getattr(gate, "item_id", "") == item.id
        and gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
    ]
    if live:
        return [f"gate:{gate.id}" for gate in live]
    if item.stage in TERMINAL_STAGES:
        return ["terminal"]
    if item.stage not in TRACK_TRANSITIONS.get(item.track, {}):
        return []
    action = STATUS_ACTIONS.get(item.status)
    return [action] if action else []


def placement(nodes: Iterable[Mapping[str, Any]], edges: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Live item nodes without a source->item->drain path, with why."""
    items = {
        node.get("id"): node
        for node in nodes
        if node.get("kind") == "item" and not _is_terminal(node)
    }
    forward: dict[Any, list[Any]] = defaultdict(list)
    backward: dict[Any, list[Any]] = defaultdict(list)
    for edge in edges:
        blocker, blocked = edge.get("blocker_id"), edge.get("blocked_id")
        forward[blocker].append(blocked)
        backward[blocked].append(blocker)

    def walk(starts: Iterable[Any], adjacency: Mapping[Any, list[Any]]) -> set[Any]:
        seen: set[Any] = set()
        stack = [start for start in starts if start]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(adjacency.get(current, ()))
        return seen

    from_source = walk(
        (node.get("id") for node in nodes if node.get("kind") == "source"), forward
    )
    to_drain = walk((node.get("id") for node in nodes if node.get("kind") == "drain"), backward)
    rows: list[dict[str, Any]] = []
    for item_id, node in items.items():
        missing = []
        if item_id not in from_source:
            missing.append("no path from a source")
        if item_id not in to_drain:
            missing.append("no path to the drain")
        if missing:
            rows.append(
                {
                    "item_id": item_id,
                    "title": node.get("title", ""),
                    "reason": " and ".join(missing),
                }
            )
    return rows


def place(
    nodes: Iterable[Mapping[str, Any]],
    edges: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Repair node/edge lists so every item has a path; return (nodes, edges, errors).

    The fallback source is the item's own source, else its track, else ``unknown``.
    The fallback drain edge is marked ``kind: "fallback"`` so a panel can show it.
    Errors survive only for a row whose identity cannot be used as a node.
    """
    nodes = [dict(node) for node in nodes]
    edges = [dict(edge) for edge in edges]
    if not any(node.get("id") == DRAIN_ID for node in nodes):
        nodes.append({"id": DRAIN_ID, "kind": "drain", "label": "Shipped"})
    by_id = {node.get("id"): node for node in nodes}
    errors: list[dict[str, Any]] = []
    for row in placement(nodes, edges):
        item_id = row["item_id"]
        node = by_id.get(item_id)
        if not item_id or node is None:
            errors.append(
                {
                    "item_id": item_id or "",
                    "title": row.get("title", ""),
                    "reason": "the item row has no id usable as a graph node",
                    "action": "repair the row's id, then re-run autofactory health",
                }
            )
            continue
        if row["reason"].startswith("no path from a source"):
            key = str(node.get("source") or node.get("track") or "unknown")
            source_id = f"source:{key}"
            if not any(existing.get("id") == source_id for existing in nodes):
                nodes.append(
                    {"id": source_id, "kind": "source", "label": key.capitalize()}
                )
                by_id[source_id] = nodes[-1]
            edges.append(
                {"blocker_id": source_id, "blocked_id": item_id, "kind": "fallback"}
            )
        if "no path to the drain" in row["reason"]:
            edges.append(
                {"blocker_id": item_id, "blocked_id": DRAIN_ID, "kind": "fallback"}
            )
    seen = {error["item_id"] for error in errors}
    for row in placement(nodes, edges):
        if (row["item_id"] or "") in seen:
            continue
        errors.append(
            {
                "item_id": row["item_id"] or "",
                "title": row.get("title", ""),
                "reason": row["reason"],
                "action": "derive a source and drain from the item row, then re-run autofactory health",
            }
        )
    return nodes, edges, errors


def _inventory(
    db: Any,
) -> tuple[list[Any], dict[str, list[Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Items plus the minimal source/dependency/drain graph used for placement checks.

    Terminal items need no node or path; only live items are inventoried.
    """
    items = db.list_items()
    live = [item for item in items if item.stage not in TERMINAL_STAGES]
    live_ids = {item.id for item in live}
    gates: list[Any] = [
        *db.list_gates(status=GateStatus.PENDING),
        *db.list_gates(status=GateStatus.DEFERRED),
    ]
    gates_by_item: dict[str, list[Any]] = defaultdict(list)
    for gate in gates:
        gates_by_item[gate.item_id].append(gate)

    dependencies = list(db.list_dependencies())
    leaves = live_ids - {
        dep.blocker_id
        for dep in dependencies
        if dep.blocker_id in live_ids and dep.blocked_id in live_ids
    }
    nodes: list[dict[str, Any]] = [
        {
            "id": item.id,
            "kind": "item",
            "title": item.title,
            "source": item.source.value,
            "track": item.track.value,
            "stage": item.stage.value,
        }
        for item in live
    ]
    nodes.extend(
        {"id": f"source:{source.value}", "kind": "source", "label": source.value.capitalize()}
        for source in {item.source for item in live}
    )
    nodes.append({"id": DRAIN_ID, "kind": "drain", "label": "Shipped"})
    edges: list[dict[str, Any]] = [
        {"blocker_id": f"source:{item.source.value}", "blocked_id": item.id}
        for item in live
    ]
    edges.extend(
        {"blocker_id": dep.blocker_id, "blocked_id": dep.blocked_id}
        for dep in dependencies
        if dep.blocker_id in live_ids and dep.blocked_id in live_ids
    )
    edges.extend(
        {"blocker_id": item.id, "blocked_id": DRAIN_ID}
        for item in live
        if item.id in leaves
    )
    return items, gates_by_item, nodes, edges


def unreachable(db: Any) -> list[dict[str, Any]]:
    """Placement errors after the deterministic repair (normally empty)."""
    _, _, nodes, edges = _inventory(db)
    _, _, errors = place(nodes, edges)
    return errors


def dead_ends(db: Any) -> list[dict[str, Any]]:
    """Items with no legal next transition or operator action."""
    items, gates_by_item, _, _ = _inventory(db)
    rows: list[dict[str, Any]] = []
    for item in items:
        if next_actions(item, gates_by_item.get(item.id, ())):
            continue
        rows.append(
            {
                "item_id": item.id,
                "title": item.title,
                "reason": (
                    f"stage {item.stage.value}/{item.status.value} has no legal "
                    "next transition or action"
                ),
                "action": "add the stage to TRACK_TRANSITIONS or the status to STATUS_ACTIONS",
            }
        )
    return rows
