"""Version consistency: pyproject is the source, the lock and the release tag must agree."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tomllib
import unittest

from autofactory import __version__


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BIN_PATH = PROJECT_ROOT / "bin" / "autofactory"


class VersionConsistencyTests(unittest.TestCase):
    def test_version_is_semver(self) -> None:
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")

    def test_lock_records_the_same_version(self) -> None:
        lock = tomllib.loads((PROJECT_ROOT / "uv.lock").read_text(encoding="utf-8"))
        versions = [pkg["version"] for pkg in lock["package"] if pkg["name"] == "autofactory"]
        self.assertEqual(versions, [__version__])

    def test_tag_matches_version(self) -> None:
        ref = os.environ.get("GITHUB_REF", "")
        if not ref.startswith("refs/tags/autofactory-"):
            return
        self.assertEqual(ref, f"refs/tags/autofactory-v{__version__}")

    def test_cli_version(self) -> None:
        proc = subprocess.run(
            [str(BIN_PATH), "--version"],
            cwd="/tmp",
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.strip().endswith(__version__), proc.stdout)


    def test_textual_lives_only_in_the_tui_extra(self) -> None:
        project = tomllib.loads(
            (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]
        self.assertEqual(project["dependencies"], [])
        extras = project["optional-dependencies"]
        self.assertEqual(extras["tui"], ["textual==8.2.8"])
        for name, pins in extras.items():
            if name == "tui":
                continue
            self.assertFalse(
                [pin for pin in pins if "textual" in pin], f"textual leaked into {name}"
            )
        lock = tomllib.loads((PROJECT_ROOT / "uv.lock").read_text(encoding="utf-8"))
        textual = [pkg["version"] for pkg in lock["package"] if pkg["name"] == "textual"]
        self.assertEqual(textual, ["8.2.8"])


if __name__ == "__main__":
    unittest.main()
