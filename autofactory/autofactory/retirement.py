"""Durable consumer for the operator's retirement batch selections.

The Lanes and Arms page records holds and selections in ``retirement_choices``.
Without a consumer a selected batch sat in the table forever: the page promised
one retirement pull request per batch but nothing turned the selection into
work.  This module is that consumer.  ``retirement-sweep`` (a scheduled task)
and the selection API call ``ensure_batch_card``: it resolves the selected arms
(expanding a lane selection through ``tools/retire-select.py``), respects holds,
and creates one support-track card per batch.  The normal support pipeline
authors the retirement pull request (recipe moves to ``attic/``, manifest, lane
docs, tests, census) and the factory merge queue lands it.  Once every target
recipe has left ``recipes/`` the sweep clears the batch's selected rows so the
next selection opens a fresh batch.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from autofactory.models import (
    ConflictError,
    Item,
    ItemKind,
    ItemSource,
    ItemStatus,
    Stage,
    Track,
    pr_slug,
    utc_now_iso,
)

BATCH_SPEC_KEY = "retirement_batch"
ACTOR = "retirement-sweep"
_TERMINAL_STATUSES = frozenset({ItemStatus.DONE, ItemStatus.RETIRED})
_PR_NUMBER = re.compile(r"/pull/(\d+)")


class RetirementRankError(RuntimeError):
    """``tools/retire-select.py`` could not rank the tree."""


def load_retirement_document(root: Path) -> dict[str, Any]:
    """The ranked lanes-and-arms document from ``tools/retire-select.py --json``."""
    root = Path(root)
    tool = root / "tools" / "retire-select.py"
    if not tool.is_file():
        raise RetirementRankError(f"tools/retire-select.py is missing under {root}")
    # A caller's GIT_DIR would answer for another repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(tool), "--json"],
            cwd=str(root),
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RetirementRankError(f"retire-select did not run: {exc}") from exc
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout).strip().splitlines()
        raise RetirementRankError(
            f"retire-select exited {proc.returncode}: "
            f"{lines[-1] if lines else 'no output'}"
        )
    try:
        document = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RetirementRankError(f"retire-select printed no JSON: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("arms"), list):
        raise RetirementRankError("retire-select printed no arms array")
    return document


def _is_recipe_path(path: str) -> bool:
    parts = path.split("/")
    return (
        len(parts) >= 3
        and parts[0] == "recipes"
        and "mods" not in parts[1:-1]
        and path.endswith((".yaml", ".yml"))
    )


def _shipped(
    path: str,
    repo_dir: Path | None,
    document: dict[str, Any] | None,
    arms_by_path: dict[str, dict[str, Any]],
) -> bool:
    """True when *path* is a recipe arm still in the shipped tree."""
    if not _is_recipe_path(path):
        return False
    if repo_dir is not None:
        return (Path(repo_dir) / path).is_file()
    return document is None or path in arms_by_path


def _arm_record(
    path: str,
    row: dict[str, Any],
    *,
    kind: str,
    target: str,
    note: str,
) -> dict[str, Any]:
    parts = path.split("/")
    return {
        "path": path,
        "lane": str(row.get("lane") or (parts[1] if len(parts) > 2 else "")),
        "stem": parts[-1].rsplit(".", 1)[0],
        "score": row.get("score"),
        "model_gb": row.get("model_gb"),
        "family": str(row.get("family") or ""),
        "verdict": str(row.get("verdict") or ""),
        "evidence_at": str(row.get("evidence_at") or row.get("last_receipt") or ""),
        "selected_as": kind,
        "selected_target": target,
        "note": note,
    }


def resolve_batch(
    db: Any,
    *,
    repo_dir: Path | None = None,
    document: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the current selected batch into concrete shipped arm targets."""
    selected = db.retirement_batch()
    if not selected:
        return {
            "batch_id": "",
            "selected": [],
            "targets": [],
            "skipped": [],
            "stale_holds": [],
            "lanes": [],
        }
    choices = db.list_retirement_choices()
    arms_by_path: dict[str, dict[str, Any]] = {}
    lanes_by_name: dict[str, dict[str, Any]] = {}
    if document:
        arms_by_path = {
            str(row.get("path") or ""): row
            for row in document.get("arms") or []
            if isinstance(row, dict) and row.get("path")
        }
        lanes_by_name = {
            str(row.get("lane") or ""): row
            for row in document.get("lanes") or []
            if isinstance(row, dict) and row.get("lane")
        }
    held_arms = {
        str(row["target"])
        for row in choices
        if str(row["target_kind"]) == "arm" and int(row.get("hold") or 0)
    }
    held_lanes = {
        str(row["target"])
        for row in choices
        if str(row["target_kind"]) == "lane" and int(row.get("hold") or 0)
    }
    targets: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    lanes: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_arm(path: str, kind: str, target: str, note: str) -> None:
        if path in held_arms:
            skipped.append({"target_kind": kind, "target": path, "reason": "held (arm)"})
            return
        if not _shipped(path, repo_dir, document, arms_by_path):
            skipped.append(
                {"target_kind": kind, "target": path, "reason": "not a shipped recipe"}
            )
            return
        if path in seen:
            return
        seen.add(path)
        targets.append(
            _arm_record(path, arms_by_path.get(path) or {}, kind=kind, target=target, note=note)
        )

    for row in selected:
        kind = str(row["target_kind"])
        target = str(row["target"])
        note = str(row.get("note") or "")
        if kind == "lane":
            if target in held_lanes:
                skipped.append({"target_kind": "lane", "target": target, "reason": "held (lane)"})
                continue
            if document is None:
                skipped.append(
                    {"target_kind": "lane", "target": target, "reason": "ranking unavailable"}
                )
                continue
            lane = lanes_by_name.get(target)
            if lane is None:
                skipped.append(
                    {"target_kind": "lane", "target": target, "reason": "lane not ranked"}
                )
                continue
            retires = [str(path) for path in lane.get("retires") or []]
            if not retires:
                skipped.append(
                    {
                        "target_kind": "lane",
                        "target": target,
                        "reason": "lane has no ranked retirable arms",
                    }
                )
            lanes.append(
                {
                    "lane": target,
                    "note": note,
                    "retires": retires,
                    "skipped": [str(path) for path in lane.get("skipped") or []],
                }
            )
            for path in retires:
                add_arm(path, "lane", target, note)
        else:
            if target in held_arms:
                skipped.append({"target_kind": "arm", "target": target, "reason": "held (arm)"})
                continue
            add_arm(target, "arm", target, note)

    stale_holds: list[dict[str, Any]] = []
    for row in choices:
        if not int(row.get("hold") or 0) or str(row["target_kind"]) != "arm":
            continue
        target = str(row["target"])
        stale = (
            not _shipped(target, repo_dir, document, arms_by_path)
            if repo_dir is not None or document is not None
            else False
        )
        if stale:
            stale_holds.append(
                {"target_kind": "arm", "target": target, "reason": "not a shipped recipe"}
            )

    targets.sort(key=lambda entry: entry["path"])
    return {
        "batch_id": str(selected[0]["batch_id"]),
        "selected": [
            {
                "target_kind": str(row["target_kind"]),
                "target": str(row["target"]),
                "note": str(row.get("note") or ""),
                "selected_at": str(row.get("selected_at") or ""),
                "batch_id": str(row.get("batch_id") or ""),
            }
            for row in selected
        ],
        "targets": targets,
        "skipped": skipped,
        "stale_holds": stale_holds,
        "lanes": lanes,
    }


def _instruction(batch: dict[str, Any]) -> str:
    lines = [
        f"Retirement batch `{batch['batch_id']}` was selected by the operator on the "
        "Lanes and Arms page. Author its one retirement pull request.",
        "",
        "Authoritative target list (`item.spec.retirement_batch.targets` in the Stage Input):",
    ]
    for target in batch["targets"]:
        details: list[str] = []
        if target.get("score") is not None:
            details.append(f"score {target['score']}")
        if target.get("evidence_at"):
            details.append(f"evidence {target['evidence_at']}")
        if target.get("verdict"):
            details.append(f"verdict {target['verdict']}")
        if target.get("model_gb") is not None:
            details.append(f"{target['model_gb']} GB")
        if target.get("family"):
            details.append(str(target["family"]))
        selected = f"selected as {target['selected_as']} `{target['selected_target']}`"
        if target.get("note"):
            selected += f" (note: {target['note']})"
        lines.append(f"- `{target['path']}`: " + "; ".join(details + [selected]))
    if batch.get("lanes"):
        lines.append("")
        lines.append(
            "Lane selections: "
            + "; ".join(
                f"`{lane['lane']}` (note `{lane['note']}`) retires "
                f"{len(lane['retires'])} arm(s)"
                for lane in batch["lanes"]
            )
            + "."
        )
    if batch.get("skipped"):
        lines.append(
            "Skipped (do not retire): "
            + "; ".join(f"`{row['target']}` — {row['reason']}" for row in batch["skipped"])
            + "."
        )
    if batch.get("stale_holds"):
        lines.append(
            "Stale hold row(s) naming a path that is no longer a shipped recipe "
            "(no-op, leave the row alone): "
            + ", ".join(f"`{row['target']}`" for row in batch["stale_holds"])
            + "."
        )
    lines += [
        "",
        "Rules for the retirement PR:",
        "1. Move each target recipe `recipes/<lane>/<file>.yaml` to its lane's attic "
        "convention: `attic/<lane>/arms/<file>.yaml` when `attic/<lane>/arms/` exists, "
        "else `attic/<lane>/<file>.yaml`. Never delete or rewrite existing `attic/` history.",
        "2. Append one provenance entry per retired arm to `attic/<lane>/ARMS-MANIFEST.md`: "
        "arm path, ranked row (score, evidence date, verdict, model GB, family), batch id, "
        "any operator note, and today's date. Keep existing manifest text intact.",
        "3. Update every shipped-tree reference to the moved arms: each affected "
        "`recipes/<lane>/README.md` (TOC, section, lane summary), other lane READMEs that "
        "link the moved recipe, `AGENTS.md` waiver/roster tables, and any "
        "test/tool/benchmarking/mod/plugin reference. The daemon removes each moved arm's "
        "root `README.md` row, footnote, and links automatically; still check the root index "
        "for prose naming the retired arm. Repoint a guard to the attic copy rather than "
        "dropping its coverage. Keep a lane README and its attic index when a lane loses its "
        "last shipped arm; the qwen3 lane selection retires both remaining qwen3 arms, so "
        "qwen3 has no shipped arms afterwards.",
        "4. If a moved arm was the last consumer of a lane-local mod, keep the mod and its "
        "guard working (move it to `attic/<lane>/mods/` only when its guard is repointed); "
        "never leave a test pointing at a moved path.",
        "5. Regenerate the census with `python3 tools/recipe-census.py --write` and include "
        "`tools/recipe-census.json`.",
        "6. Do not modify the held production arm "
        "`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`; do not delete "
        "files under `attic/`. Follow repo rules: American English, no cluster addresses or "
        "internal hostnames.",
        "7. Before finishing, run one validation command covering the census and the guards "
        "you touched (at least `python3 tools/recipe-census.py --check` plus the affected "
        "lane tests).",
        "",
        "Return JSON with `paths` naming every changed path (including the removed "
        "`recipes/<lane>/...` paths and the new `attic/<lane>/...` paths), `summary` naming "
        "the arms moved and lane docs updated, `request_boot: false`, `requires: []`, and a "
        "short `reason` naming the batch.",
    ]
    return "\n".join(lines)


def batch_items(db: Any, batch_id: str) -> list[Item]:
    """Every retirement card created for *batch_id*, oldest first."""
    clean = str(batch_id or "").strip()
    if not clean:
        return []
    found: list[Item] = []
    for item in db.list_items(include_dismissed=True):
        spec = item.spec if isinstance(item.spec, dict) else {}
        block = spec.get(BATCH_SPEC_KEY)
        if isinstance(block, dict) and str(block.get("batch_id") or "") == clean:
            found.append(item)
    found.sort(key=lambda item: (item.created_at, item.id))
    return found


def _batch_block(item: Item) -> dict[str, Any]:
    spec = item.spec if isinstance(item.spec, dict) else {}
    block = spec.get(BATCH_SPEC_KEY)
    return dict(block) if isinstance(block, dict) else {}


def _card_pr_url(item: Item) -> str:
    if item.pr_url:
        return str(item.pr_url)
    spec = item.spec if isinstance(item.spec, dict) else {}
    support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
    artifacts = support.get("artifacts") if isinstance(support.get("artifacts"), dict) else {}
    return str(artifacts.get("pr_url") or "")


def _pr_state(db: Any, pr_url: str) -> str:
    repo = pr_slug(pr_url)
    match = _PR_NUMBER.search(str(pr_url or ""))
    if not repo or match is None:
        return ""
    row = db.pull_request(repo, int(match.group(1)))
    return str(row.get("state") or "") if row is not None else ""


def _card_spec(batch: dict[str, Any], *, round_no: int) -> dict[str, Any]:
    return {
        "support": {
            "operator_instruction": _instruction(batch),
            "retirement_batch_id": batch["batch_id"],
        },
        BATCH_SPEC_KEY: {
            "batch_id": batch["batch_id"],
            "targets": batch["targets"],
            "skipped": batch["skipped"],
            "stale_holds": batch["stale_holds"],
            "lanes": batch["lanes"],
            "selected": batch["selected"],
            "round": round_no,
            "created_at": utc_now_iso(),
        },
    }


def _sync_active_card(db: Any, item: Item, batch: dict[str, Any], *, actor: str) -> bool:
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    block = spec.get(BATCH_SPEC_KEY) if isinstance(spec.get(BATCH_SPEC_KEY), dict) else {}
    wanted_block = {
        "batch_id": batch["batch_id"],
        "targets": batch["targets"],
        "skipped": batch["skipped"],
        "stale_holds": batch["stale_holds"],
        "lanes": batch["lanes"],
        "selected": batch["selected"],
        "round": int(block.get("round") or 1),
        "created_at": str(block.get("created_at") or utc_now_iso()),
    }
    support = dict(spec.get("support")) if isinstance(spec.get("support"), dict) else {}
    instruction = _instruction(batch)
    if (
        block == wanted_block
        and str(support.get("operator_instruction") or "") == instruction
    ):
        return False
    support["operator_instruction"] = instruction
    support["retirement_batch_id"] = batch["batch_id"]
    spec["support"] = support
    spec[BATCH_SPEC_KEY] = wanted_block
    try:
        db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
    except ConflictError:
        return False
    return True


def _create_card(db: Any, batch: dict[str, Any], *, round_no: int, actor: str) -> Item:
    count = len(batch["targets"])
    lanes = sorted({str(target["lane"]) for target in batch["targets"] if target["lane"]})
    where = f" ({', '.join(lanes)})" if lanes else ""
    title = f"Retire {count} ranked arm(s){where} for batch {batch['batch_id']}"
    item = db.create_item(
        kind=ItemKind.MAINTENANCE,
        title=title[:200],
        track=Track.SUPPORT,
        source=ItemSource.OPERATOR,
        stage=Stage.BACKLOG,
        status=ItemStatus.QUEUED,
        spec=_card_spec(batch, round_no=round_no),
        actor=actor,
    )
    db.append_event(
        "retirement_batch",
        batch["batch_id"],
        "retirement.card_created",
        actor=actor,
        payload={
            "batch_id": batch["batch_id"],
            "item_id": item.id,
            "round": round_no,
            "targets": [target["path"] for target in batch["targets"]],
            "skipped": batch["skipped"],
            "stale_holds": batch["stale_holds"],
        },
    )
    return item


def ensure_batch_card(
    db: Any,
    *,
    repo_dir: Path | None = None,
    document: dict[str, Any] | None = None,
    document_provider: Callable[[], dict[str, Any]] | None = None,
    batch_id: str | None = None,
    actor: str = ACTOR,
) -> dict[str, Any]:
    """Consume the selected batch into one durable retirement card.

    Idempotent on ``batch_id``: a live card is reused (its targets/instruction
    are refreshed from the current selection), a landed card clears the batch's
    selected rows, and a failed/empty batch is closed so the next selection
    starts fresh.  Raises ``RetirementRankError`` when a lane selection cannot
    be expanded because the ranked document is unavailable.
    """
    selected = db.retirement_batch()
    current_batch = str(selected[0]["batch_id"]) if selected else ""
    if not selected and not batch_id:
        return {
            "status": "idle",
            "batch_id": "",
            "targets": [],
            "detail": "no selected retirement batch",
        }
    if not selected:
        # The operator deselected every row of this batch.
        items = batch_items(db, str(batch_id or ""))
        active = next(
            (item for item in reversed(items) if item.status not in _TERMINAL_STATUSES),
            None,
        )
        if active is not None:
            try:
                db.transition_item(
                    active.id,
                    to_stage=Stage.RETIRED,
                    to_status=ItemStatus.RETIRED,
                    expected_stage=active.stage,
                    expected_status=active.status,
                    expected_version=active.version,
                    actor=actor,
                    reason="retirement batch emptied",
                    allow_pending_gates=True,
                )
            except ConflictError:
                pass
            db.append_event(
                "retirement_batch",
                str(batch_id or ""),
                "retirement.card_cancelled",
                actor=actor,
                payload={
                    "batch_id": str(batch_id or ""),
                    "item_id": active.id,
                    "reason": "batch emptied",
                },
            )
            return {
                "status": "cancelled",
                "batch_id": str(batch_id or ""),
                "card_id": active.id,
                "targets": [],
            }
        return {
            "status": "idle",
            "batch_id": str(batch_id or ""),
            "targets": [],
            "detail": "no selected retirement batch",
        }

    batch_id = current_batch
    selected_rows = list(selected)
    needs_document = any(str(row["target_kind"]) == "lane" for row in selected_rows)
    if document is None and document_provider is not None:
        try:
            document = document_provider()
        except Exception as exc:  # noqa: BLE001 - degrade for arm-only batches
            if needs_document:
                raise RetirementRankError(str(exc)) from exc
    if document is None and needs_document:
        raise RetirementRankError(
            "a lane selection needs the ranked document (tools/retire-select.py --json)"
        )
    batch = resolve_batch(db, repo_dir=repo_dir, document=document)
    items = batch_items(db, batch_id)
    active = next(
        (item for item in reversed(items) if item.status not in _TERMINAL_STATUSES),
        None,
    )
    latest = items[-1] if items else None

    if not batch["targets"]:
        held = [
            row
            for row in batch["skipped"]
            if str(row.get("reason") or "").startswith("held")
        ]
        if active is not None:
            try:
                db.transition_item(
                    active.id,
                    to_stage=Stage.RETIRED,
                    to_status=ItemStatus.RETIRED,
                    expected_stage=active.stage,
                    expected_status=active.status,
                    expected_version=active.version,
                    actor=actor,
                    reason="retirement batch has no live targets",
                    allow_pending_gates=True,
                )
            except ConflictError:
                pass
            db.append_event(
                "retirement_batch",
                batch_id,
                "retirement.card_cancelled",
                actor=actor,
                payload={
                    "batch_id": batch_id,
                    "item_id": active.id,
                    "reason": "no live targets",
                    "skipped": batch["skipped"],
                },
            )
            return {
                "status": "cancelled",
                "batch_id": batch_id,
                "card_id": active.id,
                "targets": [],
                "skipped": batch["skipped"],
            }
        if held:
            return {
                "status": "held",
                "batch_id": batch_id,
                "targets": [],
                "skipped": batch["skipped"],
                "detail": "the selected target is held",
            }
        if batch["skipped"]:
            outcome = (
                "landed"
                if latest is not None and latest.status is ItemStatus.DONE
                else "cleared"
            )
            closed = db.close_retirement_batch(
                batch_id,
                actor=actor,
                outcome=outcome,
                payload={
                    "card_id": latest.id if latest is not None else "",
                    "pr_url": _card_pr_url(latest) if latest is not None else "",
                    "targets": [],
                    "skipped": batch["skipped"],
                },
            )
            return {
                "status": "landed" if outcome == "landed" else "cleared",
                "batch_id": batch_id,
                "card_id": latest.id if latest is not None else "",
                "targets": [],
                "skipped": batch["skipped"],
                "closed": [
                    f"{row['target_kind']}:{row['target']}" for row in closed
                ],
            }
        return {
            "status": "idle",
            "batch_id": batch_id,
            "targets": [],
            "detail": "batch has no targets",
        }

    if active is not None:
        synced = _sync_active_card(db, active, batch, actor=actor)
        return {
            "status": "pending",
            "batch_id": batch_id,
            "card_id": active.id,
            "card_status": active.status.value,
            "targets": [target["path"] for target in batch["targets"]],
            "skipped": batch["skipped"],
            "synced": synced,
        }

    arms_by_path = {
        str(row.get("path") or ""): row
        for row in (document or {}).get("arms") or []
        if isinstance(row, dict) and row.get("path")
    }
    if latest is not None and latest.status is ItemStatus.RETIRED:
        closed = db.close_retirement_batch(
            batch_id,
            actor=actor,
            outcome="card_retired",
            payload={
                "card_id": latest.id,
                "status": latest.status.value,
                "targets": [target["path"] for target in batch["targets"]],
            },
        )
        return {
            "status": "failed",
            "batch_id": batch_id,
            "card_id": latest.id,
            "card_status": latest.status.value,
            "targets": [target["path"] for target in batch["targets"]],
            "detail": f"retirement card {latest.id} ended retired; selection cleared",
            "closed": [f"{row['target_kind']}:{row['target']}" for row in closed],
        }
    if latest is not None and latest.status is ItemStatus.DONE:
        card_paths = [
            str(target.get("path") or "")
            for target in _batch_block(latest).get("targets") or []
            if isinstance(target, dict) and target.get("path")
        ]
        live_card = [
            path
            for path in card_paths
            if _shipped(path, repo_dir, document, arms_by_path)
        ]
        pr_url = _card_pr_url(latest)
        if live_card:
            state = _pr_state(db, pr_url)
            if state == "closed":
                closed = db.close_retirement_batch(
                    batch_id,
                    actor=actor,
                    outcome="pr_closed",
                    payload={
                        "card_id": latest.id,
                        "pr_url": pr_url,
                        "targets": [target["path"] for target in batch["targets"]],
                    },
                )
                return {
                    "status": "failed",
                    "batch_id": batch_id,
                    "card_id": latest.id,
                    "pr_url": pr_url,
                    "detail": "retirement PR closed without landing; selection cleared",
                    "targets": [target["path"] for target in batch["targets"]],
                    "closed": [f"{row['target_kind']}:{row['target']}" for row in closed],
                }
            if not pr_url:
                closed = db.close_retirement_batch(
                    batch_id,
                    actor=actor,
                    outcome="card_no_pr",
                    payload={
                        "card_id": latest.id,
                        "targets": [target["path"] for target in batch["targets"]],
                    },
                )
                return {
                    "status": "failed",
                    "batch_id": batch_id,
                    "card_id": latest.id,
                    "detail": "retirement card finished without a PR; selection cleared",
                    "targets": [target["path"] for target in batch["targets"]],
                    "closed": [f"{row['target_kind']}:{row['target']}" for row in closed],
                }
            return {
                "status": "pending",
                "batch_id": batch_id,
                "card_id": latest.id,
                "card_status": latest.status.value,
                "pr_url": pr_url,
                "targets": [target["path"] for target in batch["targets"]],
                "detail": (
                    "retirement card done and PR merged; waiting for the working tree "
                    "to drop the retired recipes"
                    if state == "merged"
                    else "retirement card done; retirement PR awaiting merge"
                ),
            }

    card = _create_card(db, batch, round_no=len(items) + 1, actor=actor)
    return {
        "status": "created",
        "batch_id": batch_id,
        "card_id": card.id,
        "targets": [target["path"] for target in batch["targets"]],
        "skipped": batch["skipped"],
        "stale_holds": batch["stale_holds"],
    }


def run_retirement_sweep(ctx: Any) -> Any:
    """The ``retirement-sweep`` handler: turn any selected batch into one card."""
    from autofactory.scheduled import HandlerResult

    repo_dir = Path(ctx.repo_dir) if ctx.repo_dir else None
    provider = getattr(ctx, "retirement_provider", None)

    def load_doc() -> dict[str, Any]:
        if provider is not None:
            return provider()
        if repo_dir is None:
            raise RetirementRankError("no repo_dir is configured for retire-select")
        return load_retirement_document(repo_dir)

    if not ctx.db.retirement_batch():
        return HandlerResult("ok", "no selected retirement batch")
    try:
        report = ensure_batch_card(
            ctx.db,
            repo_dir=repo_dir,
            document_provider=load_doc,
            actor=ACTOR,
        )
    except RetirementRankError as exc:
        return HandlerResult("failed", f"retirement ranking unavailable: {exc}")
    status = str(report.get("status") or "")
    batch_id = str(report.get("batch_id") or "")
    if status == "created":
        return HandlerResult(
            "ok",
            f"queued card {report.get('card_id')} for batch {batch_id} "
            f"({len(report.get('targets') or [])} arm(s))",
        )
    if status == "pending":
        detail = report.get("detail") or (
            f"batch {batch_id} held by card {report.get('card_id')} "
            f"({report.get('card_status') or 'active'})"
        )
        return HandlerResult("ok", str(detail)[:500])
    if status == "landed":
        return HandlerResult("ok", f"batch {batch_id} landed; cleared selection")
    if status == "cleared":
        return HandlerResult("ok", f"batch {batch_id} had no shipped targets; cleared selection")
    if status == "held":
        return HandlerResult(
            "refused", f"batch {batch_id} targets are held; nothing queued"
        )
    if status == "cancelled":
        return HandlerResult(
            "ok", f"cancelled retirement card {report.get('card_id')} for batch {batch_id}"
        )
    if status == "failed":
        return HandlerResult(
            "refused",
            f"batch {batch_id} failed: {report.get('detail') or 'card ended without landing'}"[:500],
        )
    return HandlerResult("ok", str(report.get("detail") or status or "idle")[:500])


HANDLERS = {"retirement-sweep": run_retirement_sweep}
