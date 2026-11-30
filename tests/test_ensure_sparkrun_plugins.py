"""Guards for tools/ensure-sparkrun-plugins.py — the plugin-drop repair.

Run:
    uv run python -B -m unittest discover -s tests

Stdlib only, no network, no cluster.  No real `uv` is ever executed: the repair
path is proved against a stub that records its argv and writes the dist-info
directory itself.

What is pinned:

* the venv is read off the `sparkrun` launcher's shebang (uv-tool layout), and a
  shebang naming a python outside a venv is refused
  (`test_shebang_names_the_tool_venv`, `test_non_venv_shebang_is_refused`);
* presence is a `*.dist-info` directory in site-packages, matched on the
  normalized distribution name so dash/underscore spellings agree
  (`test_distribution_found_under_either_spelling`,
  `test_absent_distribution_reads_none`);
* fail closed with exit 2 and a message naming what was looked for when no
  launcher is on PATH or no venv is behind it
  (`test_no_sparkrun_on_path_exits_2`, `test_unresolvable_launcher_exits_2`);
* `--check` never installs and exits 1 on a missing distribution, 0 when present
  (`test_check_missing_exits_1_without_installing`, `test_check_present_exits_0`);
* the repair runs `uv pip install --python <venv python> ... -e <plugins>` and
  then re-reads the environment (`test_install_restores_the_distribution`).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "ensure-sparkrun-plugins.py"


def _load():
    spec = importlib.util.spec_from_file_location("ensure_sparkrun_plugins", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["ensure_sparkrun_plugins"] = module  # dash-named tool convention
    spec.loader.exec_module(module)
    return module


esp = _load()


def make_venv(root: Path) -> Path:
    venv = Path(root) / "venv-sparkrun"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    return venv


def make_launcher(bin_dir: Path, interpreter: Path) -> Path:
    script = Path(bin_dir) / "sparkrun"
    script.write_text(f"#!{interpreter}\nprint('sparkrun')\n")
    script.chmod(0o755)
    return script


def make_site(venv: Path, name: str | None = "sparkrun_recipe_registry_plugins-0.1.0.dist-info") -> Path:
    site = venv / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    if name:
        (site / name).mkdir()
    return site


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = esp.main(argv)
    return rc, out.getvalue(), err.getvalue()


class ShebangResolution(unittest.TestCase):
    def test_shebang_names_the_tool_venv(self):
        with tempfile.TemporaryDirectory() as td:
            venv = make_venv(td)
            script = make_launcher(td, venv / "bin" / "python")
            self.assertEqual(esp.venv_from_shebang(script), venv)
            self.assertEqual(esp.resolve_venv(script), venv)

    def test_non_venv_shebang_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "sparkrun"
            script.write_text("#!/usr/bin/python3\nprint('x')\n")
            self.assertIsNone(esp.venv_from_shebang(script))
            with mock.patch.dict(os.environ, {"PATH": td}):
                with self.assertRaises(esp.Unresolved):
                    esp.resolve_venv(script)

    def test_shebang_naming_a_python_but_without_pyvenv_cfg_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "fake" / "bin" / "python"
            fake.parent.mkdir(parents=True)
            fake.write_text("")
            script = Path(td) / "sparkrun"
            script.write_text(f"#!{fake}\n")
            self.assertIsNone(esp.venv_from_shebang(script))
            with mock.patch.dict(os.environ, {"PATH": td}):
                with self.assertRaises(esp.Unresolved):
                    esp.resolve_venv(script)

    def test_missing_site_packages_is_unresolved(self):
        with tempfile.TemporaryDirectory() as td:
            venv = make_venv(td)
            with self.assertRaises(esp.Unresolved):
                esp.site_packages(venv)


class Presence(unittest.TestCase):
    def test_distribution_found_under_either_spelling(self):
        with tempfile.TemporaryDirectory() as td:
            site = Path(td) / "site-packages"
            site.mkdir()
            (site / "sparkrun_recipe_registry_plugins-0.1.0.dist-info").mkdir()
            self.assertEqual(esp.distribution_version([site]), "0.1.0")
            (site / "sparkrun-recipe-registry-plugins-0.1.0.dist-info").mkdir()
            self.assertEqual(esp.distribution_version([site]), "0.1.0")

    def test_absent_distribution_reads_none(self):
        with tempfile.TemporaryDirectory() as td:
            site = Path(td) / "site-packages"
            site.mkdir()
            (site / "some_other_package-2.0.dist-info").mkdir()
            self.assertIsNone(esp.distribution_version([site]))


class FailClosed(unittest.TestCase):
    def test_no_sparkrun_on_path_exits_2(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"PATH": td}):
                rc, out, err = run_main(["--check"])
        self.assertEqual(rc, 2)
        self.assertIn("no sparkrun on PATH", err)
        self.assertIn("PATH=", err)

    def test_unresolvable_launcher_exits_2(self):
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "sparkrun"
            script.write_text("#!/usr/bin/python3\n")
            script.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": td}):
                rc, out, err = run_main(["--check"])
        self.assertEqual(rc, 2)
        self.assertIn("uv-tool venv", err)


class CheckAndRepair(unittest.TestCase):
    def test_check_missing_exits_1_without_installing(self):
        with tempfile.TemporaryDirectory() as td:
            venv = make_venv(td)
            make_launcher(td, venv / "bin" / "python")
            make_site(venv, None)
            with mock.patch.dict(os.environ, {"PATH": td}):
                rc, out, err = run_main(["--check"])
        self.assertEqual(rc, 1)
        self.assertIn(f"{esp.DIST}: missing", err)
        self.assertIn(str(venv), out)

    def test_check_present_exits_0(self):
        with tempfile.TemporaryDirectory() as td:
            venv = make_venv(td)
            make_launcher(td, venv / "bin" / "python")
            make_site(venv)
            with mock.patch.dict(os.environ, {"PATH": td}):
                rc, out, err = run_main(["--check", "--verbose"])
        self.assertEqual(rc, 0)
        self.assertIn("present", out)
        self.assertIn("site-packages:", out)

    def test_install_restores_the_distribution(self):
        with tempfile.TemporaryDirectory() as td:
            venv = make_venv(td)
            make_launcher(td, venv / "bin" / "python")
            site = make_site(venv, None)
            plugins = Path(td) / "plugins"
            plugins.mkdir()
            (plugins / "pyproject.toml").write_text("[project]\nname='x'\n")
            record = Path(td) / "uv-argv.txt"
            uv = Path(td) / "uv"
            uv.write_text(
                "#!/bin/sh\n"
                f'printf "%s\\n" "$@" > {record}\n'
                f'mkdir -p "{site}/sparkrun_recipe_registry_plugins-0.1.0.dist-info"\n'
            )
            uv.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": f"{td}:{os.environ['PATH']}"}):
                rc, out, err = run_main(["--doc", str(plugins)])
            argv = record.read_text().splitlines()
        self.assertEqual(rc, 0)
        self.assertIn("installed", out)
        self.assertEqual(argv[0:2], ["pip", "install"])
        self.assertIn("--python", argv)
        self.assertEqual(argv[argv.index("--python") + 1], str(venv / "bin" / "python"))
        self.assertEqual(argv[-2:], ["-e", str(plugins)])
        self.assertIn("editable_mode=compat", argv)

    def test_install_refuses_a_doc_without_pyproject(self):
        with tempfile.TemporaryDirectory() as td:
            venv = make_venv(td)
            make_launcher(td, venv / "bin" / "python")
            make_site(venv, None)
            empty = Path(td) / "empty"
            empty.mkdir()
            with mock.patch.dict(os.environ, {"PATH": td}):
                rc, out, err = run_main(["--doc", str(empty)])
        self.assertEqual(rc, 2)
        self.assertIn("no pyproject.toml", err)


if __name__ == "__main__":
    unittest.main()
