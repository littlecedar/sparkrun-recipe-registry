"""plugins/ ships as one installed distribution whose metadata sparkrun reads.

Stock sparkrun resolves a plugin's Python range only from a distribution's
``Requires-Python`` or from a managed plugin's stored ``requires_python``
(``core/plugin_compatibility.py``); a ``plugins.paths`` directory plugin is
neither, so it always reports "Python compatibility unknown". These guards keep
``plugins/pyproject.toml`` — the entry points and the two ranges
``sparkrun plugins list`` reads — from regressing. Stdlib-only: the repo carries
no ``packaging``.
"""
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS = REPO_ROOT / "plugins"


def manifest():
    return tomllib.loads((PLUGINS / "pyproject.toml").read_text(encoding="utf-8"))


def sparkrun_dependency(project):
    deps = [d for d in project.get("dependencies", []) if d.replace(" ", "").startswith("sparkrun")]
    if len(deps) != 1:
        raise AssertionError("pyproject.toml must depend on exactly one sparkrun requirement")
    return deps[0]


class PluginPackageTest(unittest.TestCase):
    def test_python_range_is_declared(self):
        self.assertRegex(manifest()["project"]["requires-python"], r"^>=\s*3\.12")

    def test_sparkrun_dependency_keeps_the_prerelease_floor(self):
        """`>=0.4.2a0` admits `0.4.x-alpha+…`; a plain `>=0.4.2` excludes every
        build in use and flips the row to incompatible."""
        self.assertIn(">=0.4.2a0", sparkrun_dependency(manifest()["project"]))
        self.assertIn("<0.5", sparkrun_dependency(manifest()["project"]))

    def test_every_entry_point_names_its_module(self):
        points = manifest()["project"]["entry-points"]["sparkrun.plugins"]
        self.assertEqual(set(points), {"aneda_runtime", "flare_glp_runtime", "pooling_bench_framework"})
        for name, target in points.items():
            with self.subTest(name):
                # Module-only value: the loader calls `EntryPoint.load()` and
                # requires a module back, so `module:function` would break it.
                self.assertEqual(target, name)
                self.assertTrue((PLUGINS / f"{name}.py").is_file(), name)

    def test_missing_dependency_fails(self):
        with self.assertRaises(AssertionError):
            sparkrun_dependency({"dependencies": []})
