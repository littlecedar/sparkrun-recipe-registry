# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remove retired recipes from the customer-facing root README index.

The root ``README.md`` carries one table row and optional lane footnote for each
shipped arm.  A retirement moves a recipe to ``attic/`` and deletes it from
``recipes/``; leaving its row or links behind advertises an arm that no longer
ships.  This module owns that removal once, so the inclusion retirement PR, the
support authoring path (including the operator retirement batch) and the
conservation gate all agree on what counts as a retired entry.

Only the retired entry is touched: its table row, a bullet that names it, and
link reference definitions that become unreferenced (or point at the retired
path).  Surrounding prose, live rows, headings, and unrelated tables stay as-is.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Iterable

LIVE_RECIPE_RE = re.compile(r"^recipes/([^/]+)/([^/]+\.ya?ml)$")
_LINK_DEF_RE = re.compile(r"^\[([^\]]+)\]:\s*(.*)$")
_REF_RE = re.compile(r"\]\[([^\]]+)\]")
_BULLET_RE = re.compile(r"^[-*] ")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[:\-|\s]+\|?\s*$")


def is_live_recipe_path(path: str) -> bool:
    """True for ``recipes/<lane>/<arm>.yaml`` (not a mod or nested artifact)."""
    return bool(LIVE_RECIPE_RE.match(str(path or "").strip().lstrip("./")))


def recipe_stem(path: str) -> str:
    name = Path(str(path or "").strip()).name
    return name[:-5] if name.endswith(".yaml") else name[:-4] if name.endswith(".yml") else name


def _boundaries(value: str) -> str:
    escaped = re.escape(value)
    return rf"(?<![\w./-]){escaped}(?![\w./-])"


def _recipe_name_re(recipe_path: str) -> list[re.Pattern[str]]:
    path = str(recipe_path or "").strip().lstrip("./")
    if not path:
        return []
    filename = Path(path).name
    return [
        re.compile(_boundaries(path)),
        re.compile(_boundaries(filename)),
        re.compile(_boundaries(recipe_stem(path))),
    ]


def names_recipe(line: str, recipe_path: str) -> bool:
    """True when *line* names the recipe by path, filename, or stem.

    Token boundaries keep a shorter stem from matching a live sibling that
    merely shares its prefix (``arm`` vs ``arm-v2``).
    """
    return any(pattern.search(line) for pattern in _recipe_name_re(recipe_path))


def _definition_targets_recipe(target: str, recipe_paths: list[str]) -> bool:
    text = str(target or "")
    return any(names_recipe(text, path) for path in recipe_paths)


def _remove_link_defs(
    lines: list[str],
    kept: list[bool],
    recipe_paths: list[str],
    removed_refs: set[str],
) -> int:
    remaining_text = "".join(line for line, keep in zip(lines, kept) if keep)
    remaining_refs = set(_REF_RE.findall(remaining_text))
    removed = 0
    for index, line in enumerate(lines):
        if not kept[index]:
            continue
        match = _LINK_DEF_RE.match(line)
        if match is None:
            continue
        label, target = match.group(1).strip(), match.group(2).strip()
        if _definition_targets_recipe(target, recipe_paths) or (
            label in removed_refs and label not in remaining_refs
        ):
            kept[index] = False
            removed += 1
    return removed


def remove_recipes_from_readme(
    content: str, recipe_paths: Iterable[str]
) -> tuple[str, int]:
    """Drop retired recipe rows, footnotes and orphan links from README text.

    Returns ``(new_content, removed_line_count)``.  A table whose every data row
    was retired is dropped too, so no header-only table advertises a lane entry
    that no longer ships.
    """
    paths = [str(path).strip().lstrip("./") for path in recipe_paths if str(path).strip()]
    if not paths or not content:
        return content, 0
    lines = content.splitlines(keepends=True)
    kept = [True] * len(lines)
    removed_lines: list[str] = []

    def drop(start: int, end: int) -> None:
        for index in range(start, end):
            if kept[index]:
                kept[index] = False
                removed_lines.append(lines[index])

    # Table rows naming a retired recipe.
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            continue
        if any(names_recipe(line, path) for path in paths):
            drop(index, index + 1)

    # Locate table blocks that lost rows; drop the block if no data row survives.
    index = 0
    while index < len(lines):
        if not lines[index].lstrip().startswith("|"):
            index += 1
            continue
        start = index
        while index < len(lines) and lines[index].lstrip().startswith("|"):
            index += 1
        end = index
        had_removed = any(not kept[i] for i in range(start, end))
        if not had_removed:
            continue
        surviving = [i for i in range(start, end) if kept[i]]
        data_survives = any(
            not _TABLE_SEPARATOR_RE.match(lines[i].strip())
            and lines[i].strip().strip("|").split("|")[0].strip().strip("`").lower()
            != "recipe"
            for i in surviving
        )
        if not data_survives:
            drop(start, end)

    # Footnote bullets (including indented continuation lines) naming a recipe.
    index = 0
    while index < len(lines):
        if not kept[index] or not _BULLET_RE.match(lines[index]):
            index += 1
            continue
        end = index + 1
        while end < len(lines) and lines[end].strip() and lines[end].startswith((" ", "\t")):
            end += 1
        if any(
            names_recipe(lines[j], path)
            for j in range(index, end)
            for path in paths
        ):
            drop(index, end)
        index = max(end, index + 1)

    removed_refs = set(_REF_RE.findall("".join(removed_lines)))
    _remove_link_defs(lines, kept, paths, removed_refs)
    if all(kept):
        return content, 0
    new_content = "".join(line for line, keep in zip(lines, kept) if keep)
    removed_count = sum(1 for keep in kept if not keep)
    return new_content, removed_count


def remove_recipe_from_readme(content: str, recipe_path: str) -> tuple[str, int]:
    return remove_recipes_from_readme(content, [recipe_path])


def remove_retired_recipes_from_root_readme(
    root: Path, recipe_paths: Iterable[str]
) -> tuple[bool, int]:
    """Rewrite ``root/README.md`` removing every retired recipe entry.

    Returns ``(changed, removed_line_count)``; a missing README is a no-op.
    """
    readme = Path(root) / "README.md"
    if not readme.is_file():
        return False, 0
    content = readme.read_text(encoding="utf-8")
    updated, removed = remove_recipes_from_readme(content, recipe_paths)
    if updated == content:
        return False, 0
    readme.write_text(updated, encoding="utf-8")
    return True, removed


def retired_recipe_paths(root: Path, candidates: Iterable[str]) -> list[str]:
    """Candidate live recipe paths whose shipped file is gone (moved/retired)."""
    root = Path(root)
    retired: list[str] = []
    for raw in candidates:
        path = str(raw or "").strip().lstrip("./")
        if not is_live_recipe_path(path):
            continue
        if (root / path).is_file():
            continue
        if path not in retired:
            retired.append(path)
    return retired
