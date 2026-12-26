# SPDX-License-Identifier: AGPL-3.0-or-later
"""One census of what the registry ships and what the factory is already working on.

The tracked artifact (``tools/recipe-census.json``) is a snapshot of
``recipes/`` and ``attic/``; the sweep adds the live queue and authored-but-
unlanded arms from the database so a Discovery turn never proposes something
the tree or the pipeline already covers. One parser for both, deterministic
output: two runs on the same tree are byte-identical.
"""

from __future__ import annotations

from pathlib import Path
import json
from typing import Any, Iterable

from .recipe_index import normalize_family, normalize_quant, normalize_runtime, recipe_facts

CENSUS_PATH = "tools/recipe-census.json"
CENSUS_VERSION = 1

# The Discovery prompt reaches omp on its stdin (the runner never puts it in
# argv), so ARG_MAX is not the limit: the model context is. The census is the
# one unbounded block in that prompt, so cap it here and keep the assembled
# prompt well inside the context window with room for the stage template.
CENSUS_BUDGET_CHARS = 120_000
# Rows kept per list when the census has to be summarised (the newest first).
CENSUS_KEEP_ENTRIES = 40
# Family/quant names kept per aggregate; the rest collapse into a count.
CENSUS_AGGREGATE_ENTRIES = 50

# The stages a Discovery card waits at, and the stages an authored arm sits in.
QUEUED_STAGES = frozenset({"intake_new", "intake_repin"})
UNLANDED_STAGES = frozenset({"pre_production", "inclusion_assessment"})


def _selected(repo_dir: Path) -> list[tuple[Path, str]]:
    """Every recipe file the census counts: shipped lanes, then attic (no arms/profiles)."""
    rows: list[tuple[Path, str]] = []
    shipped = Path(repo_dir) / "recipes"
    if shipped.is_dir():
        for path in sorted(shipped.glob("*/*.yaml")):
            if path.parent.name == "mods":
                continue
            rows.append((path, "shipped"))
    attic = Path(repo_dir) / "attic"
    if attic.is_dir():
        for path in sorted(attic.glob("*/*.yaml")):
            if path.parent.name in {"mods", "profiles"}:
                continue
            rows.append((path, "attic"))
        for path in sorted(attic.glob("*/arms/*.yaml")):
            rows.append((path, "attic"))
    return rows


def _recipe_row(repo_dir: Path, path: Path, status: str) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    facts = recipe_facts(text)
    if not facts["model"]:
        return None  # model-less recipes are rows, never arms
    relative = path.relative_to(repo_dir).as_posix()
    return {
        "path": relative,
        "status": status,
        "lane": path.relative_to(repo_dir).parts[1],
        "family": facts["family"],
        **{key: facts[key] for key in (
            "model", "model_revision", "served", "runtime", "quant",
            "model_params", "model_dtype", "kv_dtype", "tags", "license",
            "eval_only", "base_model", "draft_model", "container",
            "min_nodes", "max_nodes",
        )},
    }


def _families(recipes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in recipes:
        if row["family"]:
            grouped.setdefault(row["family"], []).append(row)
    rows: list[dict[str, Any]] = []
    for family, members in grouped.items():
        shipped = sorted(row["path"] for row in members if row["status"] == "shipped")
        attic = sorted(row["path"] for row in members if row["status"] == "attic")
        rows.append(
            {
                "family": family,
                "shipped": len(shipped),
                "attic": len(attic),
                "quants": sorted({row["quant"] for row in members if row["quant"]}),
                "runtimes": sorted({row["runtime"] for row in members if row["runtime"]}),
                "sizes": sorted({row["model_params"] for row in members if row["model_params"]}),
                "shipped_path": shipped[0] if shipped else "",
            }
        )
    return sorted(rows, key=lambda row: row["family"])


def build_census(repo_dir: Path, *, source_commit: str = "") -> dict[str, Any]:
    """The snapshot document: per-recipe facts, aggregates, and one row per family."""
    recipes: list[dict[str, Any]] = []
    for path, status in _selected(Path(repo_dir)):
        row = _recipe_row(Path(repo_dir), path, status)
        if row is not None:
            recipes.append(row)
    recipes.sort(key=lambda row: (0 if row["status"] == "shipped" else 1, row["lane"], row["path"]))
    aggregates = {
        "by_status": {
            status: sum(1 for row in recipes if row["status"] == status)
            for status in ("shipped", "attic")
        },
        "by_lane": {},
    }
    for row in recipes:
        lane_counts = aggregates["by_lane"].setdefault(row["lane"], {"shipped": 0, "attic": 0})
        lane_counts[row["status"]] += 1
    families = _families(recipes)
    return {
        "version": CENSUS_VERSION,
        "source_commit": str(source_commit or ""),
        "recipes": recipes,
        "families": families,
        "aggregates": aggregates,
        "counts": {"recipes": len(recipes), "families": len(families)},
    }


def census_text(document: dict[str, Any]) -> str:
    """Canonical serialization: sorted keys, one-space indent, trailing newline."""
    return json.dumps(document, indent=1, sort_keys=True) + "\n"


def _spec(item: Any) -> dict[str, Any]:
    value = getattr(item, "spec", None)
    return value if isinstance(value, dict) else {}


def queued_row(item: Any) -> dict[str, Any]:
    spec = _spec(item)
    return {
        "id": item.id,
        "title": item.title,
        "model_repo": item.model_repo,
        "family": normalize_family(item.title or item.model_repo),
        "quant": str(spec.get("quantization") or ""),
        "runtime": str(getattr(item, "runtime_name", "") or ""),
        "created_at": item.created_at,
    }


def unlanded_row(item: Any) -> dict[str, Any]:
    spec = _spec(item)
    stage = getattr(getattr(item, "stage", None), "value", "")
    return {
        "id": item.id,
        "stage": stage,
        "path": str(getattr(item, "recipe_path", "") or spec.get("recipe_path") or ""),
        "family": normalize_family(item.title or item.model_repo),
        "quant": str(spec.get("quantization") or ""),
        "runtime": str(getattr(item, "runtime_name", "") or ""),
        "created_at": item.created_at,
    }


def is_unlanded(item: Any) -> bool:
    stage = getattr(getattr(item, "stage", None), "value", "")
    spec = _spec(item)
    return bool(
        stage in UNLANDED_STAGES
        or str(getattr(item, "recipe_path", "") or "").strip()
        or str(spec.get("recipe_path") or "").strip()
    )


def live_census(
    snapshot: dict[str, Any], items: Iterable[Any], *, stale: bool = False
) -> dict[str, Any]:
    """The injected payload: the snapshot plus the live queue and unlanded arms."""
    queued: list[dict[str, Any]] = []
    unlanded: list[dict[str, Any]] = []
    for item in items:
        stage = getattr(getattr(item, "stage", None), "value", "")
        if stage in QUEUED_STAGES and getattr(getattr(item, "status", None), "value", "") == "queued":
            queued.append(queued_row(item))
        elif is_unlanded(item):
            unlanded.append(unlanded_row(item))
    queued.sort(key=lambda row: (row["created_at"], row["id"]))
    unlanded.sort(key=lambda row: (row["created_at"], row["id"]))
    return {
        "snapshot": snapshot,
        "queued": queued,
        "unlanded": unlanded,
        "counts": {
            "recipes": len(snapshot.get("recipes") or []),
            "queued": len(queued),
            "unlanded": len(unlanded),
        },
        "stale": bool(stale),
    }


def _census_size(document: dict[str, Any]) -> int:
    """The census's size inside the stage block the runner serialises (indent two)."""
    return len(json.dumps({"census": document}, indent=2, sort_keys=True))


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts by family and quantization for rows dropped from the injected detail."""
    by_family: dict[str, int] = {}
    by_quant: dict[str, int] = {}
    for row in rows:
        family = str(row.get("family") or "")
        quant = str(row.get("quant") or "")
        if family:
            by_family[family] = by_family.get(family, 0) + 1
        if quant:
            by_quant[quant] = by_quant.get(quant, 0) + 1

    def ranked(counts: dict[str, int]) -> dict[str, int]:
        ordered = sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))
        return dict(ordered[:CENSUS_AGGREGATE_ENTRIES])

    return {
        "omitted": len(rows),
        "families": len(by_family),
        "by_family": ranked(by_family),
        "by_quant": ranked(by_quant),
    }


def _newest(rows: list[dict[str, Any]], keep: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The ``keep`` newest rows (the lists are oldest-first) and the rest."""
    if len(rows) <= keep:
        return rows, []
    if keep <= 0:
        return [], rows
    return rows[-keep:], rows[:-keep]


def _shrink(
    census: dict[str, Any], keep: int, *, compact_families: bool
) -> dict[str, Any]:
    """The census with every list cut to ``keep`` rows and a marker naming the rest."""
    snapshot = dict(census.get("snapshot") or {})
    queued, dropped_queued = _newest(list(census.get("queued") or []), keep)
    unlanded, dropped_unlanded = _newest(list(census.get("unlanded") or []), keep)
    recipes = list(snapshot.get("recipes") or [])
    recipes_kept, dropped_recipes = recipes[:keep], recipes[keep:]
    snapshot["recipes"] = recipes_kept
    if compact_families:
        # Family coverage survives as a name and its shipped/attic counts; the
        # quants, runtimes, sizes and shipped path per family do not.
        snapshot["families"] = [
            {
                "family": str(row.get("family") or ""),
                "shipped": int(row.get("shipped") or 0),
                "attic": int(row.get("attic") or 0),
            }
            for row in snapshot.get("families") or []
        ]
    summarised = {
        "marker": (
            "census over budget: omitted "
            f"{len(dropped_queued)} of {len(queued) + len(dropped_queued)} queued, "
            f"{len(dropped_unlanded)} of {len(unlanded) + len(dropped_unlanded)} unlanded, "
            f"{len(dropped_recipes)} of {len(recipes)} recipes rows; per-family and "
            "per-quant counts kept in `summarised`"
        ),
        "queued": _aggregate(dropped_queued),
        "unlanded": _aggregate(dropped_unlanded),
        "recipes": _aggregate(dropped_recipes),
    }
    return {
        **census,
        "snapshot": snapshot,
        "queued": queued,
        "unlanded": unlanded,
        "summarised": summarised,
    }


def summarised_census(
    census: dict[str, Any],
    *,
    budget: int = CENSUS_BUDGET_CHARS,
    keep: int = CENSUS_KEEP_ENTRIES,
) -> dict[str, Any]:
    """Bound the injected census; over budget, aggregate rows and name what was dropped.

    Deterministic: the same census always yields the same kept rows, aggregates
    and marker. Under budget the document is returned unchanged (no marker).
    """
    if _census_size(census) <= budget:
        return census
    while True:
        document = _shrink(census, keep, compact_families=keep <= 0)
        if _census_size(document) <= budget or keep <= 0:
            return document
        keep //= 2


def snapshot_source_commit(snapshot: dict[str, Any]) -> str:
    return str(snapshot.get("source_commit") or "")


def load_snapshot(repo_dir: Path) -> dict[str, Any]:
    """The tracked snapshot; an unreadable or missing file is an empty census."""
    path = Path(repo_dir) / CENSUS_PATH
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def normalize_variant(family: str, size: str, quant: str, runtime: str) -> tuple[str, str, str, str] | None:
    """The duplicate key, or ``None`` unless all four parts are known."""
    family_key = normalize_family(family)
    quant_key = normalize_quant(quant)
    runtime_key = normalize_runtime(runtime)
    if not (family_key and size and quant_key and runtime_key):
        return None
    return family_key, size.lower(), quant_key, runtime_key
