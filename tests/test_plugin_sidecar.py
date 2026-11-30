"""Every plugins/*.toml sidecar declares the Python range sparkrun's compatibility check reads.

`metadata_for_plugin` maps a sidecar `python` key to `requires_python`; a directory plugin
has no distribution, so this file is the only place the range can come from. Stdlib-only:
the repo carries no `packaging`.
"""
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS = REPO_ROOT / "plugins"


def declared_python(manifest):
    value = manifest.get("python")
    if not isinstance(value, str) or not value.strip():
        raise AssertionError("plugin.toml must declare a python range")
    return value


def load(path):
    return declared_python(tomllib.loads(Path(path).read_text(encoding="utf-8")))


class PluginSidecarTest(unittest.TestCase):
    def test_every_manifest_parses_and_declares_python(self):
        manifests = sorted(PLUGINS.glob("*.toml"))
        self.assertTrue(manifests, "no plugins/*.toml sidecars found")
        for path in manifests:
            with self.subTest(path.name):
                self.assertRegex(load(path), r"^>=\s*3\.12")

    def test_missing_python_key_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plugin.toml"
            path.write_text('sparkrun = ">=0.4.2a0,<0.5"\n', encoding="utf-8")
            with self.assertRaises(AssertionError):
                load(path)
