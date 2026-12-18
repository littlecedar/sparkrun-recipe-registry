"""The repo root is a sparkrun managed-plugin source (`sparkrun plugins add`).

Stock sparkrun reads these files statically before executing anything
(`core/plugin_manifest.py`): `plugin.toml` names the payload, its module and its
compatibility ranges; the root `pyproject.toml` supplies the distribution
version, Python range and dependencies; and the payload's `__init__.py` carries
the literal ``SPARKRUN_PLUGIN_API_VERSION``. Stdlib-only: parse, never import
the plugin (it needs sparkrun).
"""

from __future__ import annotations

import ast
import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin.toml"
PROJECT = ROOT / "pyproject.toml"
ENTRY_POINTS = ROOT / "plugins" / "pyproject.toml"


def load(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def api_version(init: Path) -> object:
    """The literal module-level ``SPARKRUN_PLUGIN_API_VERSION``, as sparkrun reads it."""
    for node in ast.parse(init.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SPARKRUN_PLUGIN_API_VERSION" for target in node.targets
        ):
            return ast.literal_eval(node.value)
    return None


class PluginManifestTest(unittest.TestCase):
    def setUp(self):
        self.manifest = load(PLUGIN)
        self.project = load(PROJECT)["project"]

    def test_schema_is_one(self):
        self.assertIs(type(self.manifest.get("schema")), int)
        self.assertEqual(self.manifest["schema"], 1)

    def test_name_is_a_safe_plugin_id(self):
        self.assertRegex(self.manifest["name"], r"^[a-zA-Z][a-zA-Z0-9_-]{0,99}$")

    def test_module_is_a_dotted_package_name(self):
        self.assertRegex(self.manifest["module"], r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")

    def test_source_is_a_relative_package_with_the_api_literal(self):
        source = Path(self.manifest["source"])
        self.assertFalse(source.is_absolute())
        self.assertNotIn("..", source.parts)
        init = ROOT / source / "__init__.py"
        self.assertTrue(init.is_file(), init)
        version = api_version(init)
        self.assertIs(type(version), int, "declare a literal SPARKRUN_PLUGIN_API_VERSION")
        self.assertEqual(version, 1)

    def test_source_holds_all_entry_point_modules(self):
        source = ROOT / self.manifest["source"]
        points = load(ENTRY_POINTS)["project"]["entry-points"]["sparkrun.plugins"]
        self.assertEqual(set(points), {"aneda_runtime", "flare_glp_runtime", "pooling_bench_framework"})
        for name, target in points.items():
            with self.subTest(name):
                # Module-only value: the entry-point loader requires a module back.
                self.assertEqual(target, name)
                self.assertTrue((source / f"{target}.py").is_file(), target)

    def test_project_metadata_is_static(self):
        dynamic = set(self.project.get("dynamic", ()))
        self.assertFalse(dynamic & {"name", "version", "requires-python", "dependencies"})
        self.assertEqual(self.project["name"], "sparkrun-recipe-registry")
        self.assertRegex(self.project["version"], r"^\d+\.\d+\.\d+")
        self.assertRegex(self.project["requires-python"], r"^>=\s*3\.12")

    def test_dependencies_declare_the_host_range(self):
        """`>=0.4.2a0` admits the `0.4.x-alpha+…` builds in use; `>=0.4.2` excludes them."""
        deps = [dep for dep in self.project["dependencies"] if re.match(r"sparkrun\b", dep)]
        self.assertEqual(len(deps), 1)
        self.assertIn(">=0.4.2a0", deps[0])
        self.assertIn("<0.5", deps[0])

    def test_uv_does_not_install_sparkrun_into_the_repo_venv(self):
        """tools/ and tests/ are stdlib-only; the venv keeps only the vendored jinja2."""
        uv = load(PROJECT)["tool"]["uv"]
        self.assertIs(uv["package"], False)
        self.assertIn("sparkrun", uv["exclude-dependencies"])

    def test_the_template_dependency_stays_a_dev_group(self):
        """`uv sync` installs jinja2 by default; listing it as a runtime dependency
        would make sparkrun's compatibility check demand it of the host."""
        dev = load(PROJECT)["dependency-groups"]["dev"]
        self.assertTrue(any(dep.startswith("jinja2") for dep in dev), dev)


if __name__ == "__main__":
    unittest.main()
