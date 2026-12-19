"""Durable guard for every active ``-weightless`` recipe.

Every ``-weightless`` recipe serves one stock name and one steered name from a
single deployment.  This guard requires both names to be declared distinctly
and named in the recipe description and lane documentation; the autofactory
performance pipeline separately requires both names' throughput, quality and
refusal receipts before a ``-weightless`` arm can measure.  Stdlib-only, like
the other recipe guards, because the repo test environment has no PyYAML.

Run:
    python3 -B -m unittest tests.test_weightless_recipes -v
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RECIPES_ROOT = REPO_ROOT / "recipes"
WEIGHTLESS_RE = re.compile(r"(?:^|-)weightless(?:-|$)")
_BLOCK = {"", ">", ">-", "|", "|-", ">+", "|+"}


def _strip_comment_lines(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def _unquote(val: str) -> str:
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        return val[1:-1]
    return val


def _section(text: str, top_key: str) -> list[str]:
    lines = text.splitlines()
    out: list[str] = []
    inside = False
    for ln in lines:
        if re.match(r"^%s:" % re.escape(top_key), ln):
            inside = True
            continue
        if not inside:
            continue
        if ln.strip() and not ln[0].isspace():
            break
        out.append(ln)
    return out


def _block(body_lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in body_lines:
        m = re.match(r"^\s+([A-Za-z_][A-Za-z0-9_.]*):\s*(.*)$", ln)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in _BLOCK:
            continue
        out[key] = _unquote(val)
    return out


def _description(text: str) -> str:
    m = re.search(r"^description:\s*(\S.*?)\s*$", text, re.M)
    if m and m.group(1) not in _BLOCK:
        return _unquote(m.group(1))
    body = _section(text, "description")
    return " ".join(ln.strip() for ln in body if ln.strip())


def check_weightless_recipe(recipe_path: Path, text: str, lane_docs: dict[str, str]) -> list[str]:
    """Return every missing dual-name contract item; an empty list is a pass."""
    clean = _strip_comment_lines(text)
    defaults = _block(_section(clean, "defaults"))
    env = _block(_section(clean, "env"))
    description = _description(clean)
    primary = defaults.get("served_model_name", "").strip()
    steered = (
        defaults.get("steered_model_name")
        or defaults.get("weightless_model_name")
        or env.get("WEIGHTLESS_STEER_MODEL")
        or ""
    ).strip()
    issues: list[str] = []
    if not primary:
        issues.append("missing defaults.served_model_name (unsteered served name)")
    if not steered:
        issues.append(
            "missing steered served name "
            "(defaults.steered_model_name, defaults.weightless_model_name, or env.WEIGHTLESS_STEER_MODEL)"
        )
    if primary and steered and primary == steered:
        issues.append(f"unsteered and steered names are identical ({primary!r})")
    if primary and primary not in description:
        issues.append(f"description does not name unsteered served name {primary!r}")
    if steered and steered not in description:
        issues.append(f"description does not name steered served name {steered!r}")
    docs = "\n".join(lane_docs.values())
    if primary and primary not in docs:
        issues.append(f"lane docs do not name unsteered served name {primary!r}")
    if steered and steered not in docs:
        issues.append(f"lane docs do not name steered served name {steered!r}")
    return issues


def weightless_recipe_paths() -> list[Path]:
    return sorted(
        path
        for path in RECIPES_ROOT.rglob("*.yaml")
        if WEIGHTLESS_RE.search(path.stem)
    )


def lane_docs_for(recipe_path: Path) -> dict[str, str]:
    rel = recipe_path.relative_to(RECIPES_ROOT)
    lane_dir = RECIPES_ROOT / rel.parts[0]
    if not lane_dir.is_dir():
        return {}
    return {
        doc.name: doc.read_text(encoding="utf-8", errors="replace")
        for doc in sorted(lane_dir.glob("*.md"))
        if doc.is_file()
    }


class WeightlessRecipeContract(unittest.TestCase):
    def test_every_active_weightless_recipe_declares_and_documents_both_names(self) -> None:
        paths = weightless_recipe_paths()
        self.assertGreaterEqual(
            len(paths),
            2,
            "no -weightless recipes discovered (expected the Flare and 1017 weightless recipes)",
        )
        for path in paths:
            rel = path.relative_to(REPO_ROOT)
            issues = check_weightless_recipe(
                path,
                path.read_text(encoding="utf-8"),
                lane_docs_for(path),
            )
            self.assertEqual(issues, [], f"{rel}: " + "; ".join(issues))


class WeightlessRecipeNegativeControls(unittest.TestCase):
    BASE_RECIPE = """recipe_version: "2"
description: >-
  Serves stock-model and steered-model from one deployment.
defaults:
  served_model_name: stock-model
  steered_model_name: steered-model
"""
    BASE_DOCS = {"README.md": "Serves stock-model and steered-model.\n"}

    def _issues(self, recipe: str = BASE_RECIPE, docs: dict[str, str] | None = None) -> list[str]:
        return check_weightless_recipe(
            Path("recipes/ds4/synthetic-weightless.yaml"),
            recipe,
            self.BASE_DOCS if docs is None else docs,
        )

    def test_clean_fixture_passes(self) -> None:
        self.assertEqual(self._issues(), [])

    def test_missing_unsteered_name_fails(self) -> None:
        recipe = self.BASE_RECIPE.replace("  served_model_name: stock-model\n", "")
        issues = self._issues(recipe)
        self.assertTrue(any("served_model_name" in issue for issue in issues), issues)

    def test_missing_steered_name_fails(self) -> None:
        recipe = self.BASE_RECIPE.replace("  steered_model_name: steered-model\n", "")
        issues = self._issues(recipe)
        self.assertTrue(any("steered served name" in issue for issue in issues), issues)

    def test_identical_names_fail(self) -> None:
        recipe = self.BASE_RECIPE.replace("steered_model_name: steered-model", "steered_model_name: stock-model")
        issues = self._issues(recipe)
        self.assertTrue(any("identical" in issue for issue in issues), issues)

    def test_description_missing_a_name_fails(self) -> None:
        recipe = self.BASE_RECIPE.replace("Serves stock-model and steered-model", "Serves stock-model")
        issues = self._issues(recipe)
        self.assertTrue(any("description does not name steered" in issue for issue in issues), issues)

    def test_lane_docs_missing_a_name_fail(self) -> None:
        issues = self._issues(docs={"README.md": "Serves stock-model only.\n"})
        self.assertTrue(any("lane docs do not name steered" in issue for issue in issues), issues)

    def test_weightless_model_name_and_env_fallback_are_accepted(self) -> None:
        recipe = self.BASE_RECIPE.replace(
            "  steered_model_name: steered-model\n",
            "  weightless_model_name: steered-model\n",
        )
        self.assertEqual(self._issues(recipe), [])
        env_recipe = self.BASE_RECIPE.replace(
            "  steered_model_name: steered-model\n",
            "env:\n  WEIGHTLESS_STEER_MODEL: steered-model\n",
        )
        self.assertEqual(self._issues(env_recipe), [])


if __name__ == "__main__":
    unittest.main()
