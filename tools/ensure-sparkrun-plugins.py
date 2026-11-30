#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep the registry's plugin distribution in the sparkrun tool venv.

Why this exists.  The Aneda runtime is `plugins/aneda_runtime.py`, shipped as a
distribution (`plugins/pyproject.toml`) and installed **editable** into the
uv-tool venv that runs sparkrun.  `sparkrun update` on a git channel always runs
`uv tool install <channel> --force` (`cli/_self_update.py:122`), which recreates
that venv; the editable installs go with it, both plugin rows vanish and
`runtime: aneda` recipes cannot launch.  Measured 2026-11-30: the rows were
gone after an update and re-running the `uv pip install` line restored
`installed  compatible`.  A prose step a routine command can skip is a
landmine, so the head's relaunch scripts run this first.

The install stays editable on purpose (`editable_mode=compat`, so sparkrun's
`physical_origin` sees the module): source edits take effect without a
reinstall, and the only way the distribution drops is the tool venv being
recreated.  This tool is that recreation's repair, not a snapshot deployer.

Usage:
    tools/ensure-sparkrun-plugins.py              # install if missing
    tools/ensure-sparkrun-plugins.py --check      # report only, exit 1 if missing
    tools/ensure-sparkrun-plugins.py --doc <dir>  # plugins dir (default: this clone's)
    tools/ensure-sparkrun-plugins.py --verbose

Exit: 0 present or installed, 1 missing under --check, 2 the environment could
not be determined (fail closed, naming what was looked for).

Stdlib only, like every tool here.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DIST = "sparkrun-recipe-registry-plugins"
REPO = Path(__file__).resolve().parent.parent
DEFAULT_PLUGINS = REPO / "plugins"


class Unresolved(Exception):
    """The tool venv or its site-packages could not be identified."""


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


def venv_from_shebang(script: Path) -> Path | None:
    """The venv whose `bin/python` a `#!`-launched script names, else None."""
    try:
        first = script.read_text(errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first.startswith("#!"):
        return None
    words = first[2:].split()
    if not words:
        return None
    interpreter = Path(words[0])
    if not interpreter.name.startswith("python"):
        return None
    venv = interpreter.parent.parent
    if (venv / "pyvenv.cfg").is_file() and (venv / "bin" / "python").exists():
        return venv
    return None


def site_packages(venv: Path) -> list[Path]:
    candidates = sorted((venv / "lib").glob("python*/site-packages"))
    if not candidates:
        raise Unresolved(f"no lib/python*/site-packages under {venv}")
    return candidates


def distribution_version(site_dirs: list[Path], dist: str = DIST) -> str | None:
    """The installed version read off the dist-info directory name, else None."""
    wanted = normalized(dist)
    for site in site_dirs:
        for info in sorted(site.glob("*.dist-info")):
            name, _, version = info.name[: -len(".dist-info")].rpartition("-")
            if normalized(name) == wanted:
                return version or "unknown"
    return None


def resolve_venv(sparkrun: Path) -> Path:
    venv = venv_from_shebang(sparkrun)
    if venv is not None:
        return venv
    uv = shutil.which("uv")
    if uv is not None:
        out = subprocess.run([uv, "tool", "dir"], capture_output=True, text=True)
        if out.returncode == 0:
            candidate = Path(out.stdout.strip()) / "sparkrun"
            if (candidate / "pyvenv.cfg").is_file() and (candidate / "bin" / "python").exists():
                return candidate
    raise Unresolved(
        f"{sparkrun} names no uv-tool venv (its shebang names neither a venv with "
        f"pyvenv.cfg nor a bin/python), and `uv tool dir`/sparkrun does not either"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="report only; exit 1 when missing")
    ap.add_argument("--doc", default=str(DEFAULT_PLUGINS), metavar="DIR",
                    help="plugins directory to install (default: this clone's plugins/)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    sparkrun = shutil.which("sparkrun")
    if not sparkrun:
        print(f"error: no sparkrun on PATH; the launcher is how the tool venv is found "
              f"(PATH={os.environ.get('PATH', '')})", file=sys.stderr)
        return 2
    try:
        venv = resolve_venv(Path(sparkrun))
        sites = site_packages(venv)
    except Unresolved as exc:
        print(f"error: cannot determine the sparkrun tool venv: {exc}", file=sys.stderr)
        return 2

    print(f"sparkrun: {sparkrun}")
    print(f"venv: {venv}")
    if args.verbose:
        for site in sites:
            print(f"site-packages: {site}")

    version = distribution_version(sites)
    if version is not None:
        print(f"{DIST} {version}: present")
        return 0
    if args.check:
        print(f"{DIST}: missing in {venv}", file=sys.stderr)
        return 1

    doc = Path(args.doc).expanduser()
    if not (doc / "pyproject.toml").is_file():
        print(f"error: {doc} has no pyproject.toml; refusing to install from it", file=sys.stderr)
        return 2
    cmd = ["uv", "pip", "install", "--python", str(venv / "bin" / "python"),
           "--config-settings", "editable_mode=compat", "-e", str(doc)]
    print("installing: " + " ".join(cmd))
    try:
        rc = subprocess.run(cmd).returncode
    except FileNotFoundError:
        print("error: `uv` not found on PATH; cannot restore the install", file=sys.stderr)
        return 2
    if rc != 0:
        print(f"error: uv pip install exited {rc}", file=sys.stderr)
        return 2
    version = distribution_version(site_packages(venv))
    if version is None:
        print(f"error: install exited 0 but {DIST} is still absent from {venv}", file=sys.stderr)
        return 2
    print(f"{DIST} {version}: installed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
