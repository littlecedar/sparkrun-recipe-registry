# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Behavioral guards for the Flare preparation dependency check."""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RECIPE_DIR = REPO / "recipes" / "ds4"
HELPER_PATH = RECIPE_DIR / "check_flare_prepare_dependencies.py"
DOCKERFILE_PATH = RECIPE_DIR / "Dockerfile.flare-dsv41-weightless-prepare"
DOCKERIGNORE_PATH = RECIPE_DIR / "Dockerfile.flare-dsv41-weightless-prepare.dockerignore"
MODULE_NAME = "check_flare_prepare_dependencies"


def load_helper():
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    spec = importlib.util.spec_from_file_location(MODULE_NAME, HELPER_PATH)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {HELPER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def make_distribution(
    *,
    name: str = "nvidia-cusparselt-cu13",
    version: str = "0.8.1",
    tag: str = "py3-none-manylinux2014_sbsa",
    library: bytes | None = None,
) -> tuple[tempfile.TemporaryDirectory, importlib.metadata.PathDistribution, bytes]:
    if library is None:
        image = bytearray(20)
        image[:7] = b"\x7fELF\x02\x01\x01"
        image[18:20] = (183).to_bytes(2, "little")
        library = bytes(image)

    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name)
    dist_info = root / f"{name.replace('-', '_')}-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
    (dist_info / "WHEEL").write_text(f"Wheel-Version: 1.0\nTag: {tag}\n")

    relative_library = Path("nvidia/cusparselt/lib/libcusparseLt.so.0")
    library_path = root / relative_library
    library_path.parent.mkdir(parents=True)
    library_path.write_bytes(library)
    digest = base64.urlsafe_b64encode(hashlib.sha256(library).digest()).decode().rstrip("=")
    (dist_info / "RECORD").write_text(
        f"{relative_library.as_posix()},sha256={digest},{len(library)}\n"
    )
    return directory, importlib.metadata.PathDistribution(dist_info), library


def docker_helper_wiring_is_valid(dockerfile: str, dockerignore: str) -> bool:
    try:
        sync = dockerfile.index("uv sync --project /opt/flare/recipes")
        copy = dockerfile.index(
            "COPY check_flare_prepare_dependencies.py "
            "/opt/flare/check_flare_prepare_dependencies.py"
        )
        check = dockerfile.index(
            "/opt/flare/.venv/bin/python "
            "/opt/flare/check_flare_prepare_dependencies.py"
        )
        build = dockerfile.index("cargo build --locked --release")
    except ValueError:
        return False
    return sync < copy < check < build and "!check_flare_prepare_dependencies.py" in dockerignore


class KnownWheelDiagnostic(unittest.TestCase):
    def setUp(self):
        self.helper = load_helper()
        self.output = (
            "Using Python 3.14.10 environment at: /tmp/venv\n"
            "Checked 93 packages in 25ms\n"
            "Found 1 incompatibility\n"
            "The package `nvidia-cusparselt-cu13` was built for a different platform\n"
        )

    def test_accepts_uv_singular_package_count(self):
        output = (
            "Using Python 3.14.10 environment at: /tmp/venv\n"
            "Checked 1 package in 0.17ms\n"
            "Found 1 incompatibility\n"
            "The package `nvidia-cusparselt-cu13` was built for a different platform\n"
        )
        self.assertTrue(self.helper._has_only_platform_diagnostic(output))

    def test_accepts_only_the_verified_arm64_wheel_diagnostic(self):
        temporary, distribution, library = make_distribution()
        self.addCleanup(temporary.cleanup)

        self.assertTrue(
            self.helper._accept_known_failure(
                self.output,
                system="Linux",
                machine="aarch64",
                distribution=distribution,
                expected_library_sha256=hashlib.sha256(library).hexdigest(),
            )
        )

    def test_rejects_an_unrelated_or_additional_diagnostic(self):
        temporary, distribution, library = make_distribution()
        self.addCleanup(temporary.cleanup)
        expected_hash = hashlib.sha256(library).hexdigest()

        for output in (
            self.output + "Package example requires missing-dependency\n",
            self.output.replace("Found 1 incompatibility", "Found 2 incompatibilities"),
            self.output + "The package `nvidia-cusparselt-cu13` was built for a different platform\n",
        ):
            with self.subTest(output=output):
                self.assertFalse(
                    self.helper._accept_known_failure(
                        output,
                        system="Linux",
                        machine="aarch64",
                        distribution=distribution,
                        expected_library_sha256=expected_hash,
                    )
                )

    def test_rejects_other_platforms_and_architectures(self):
        temporary, distribution, library = make_distribution()
        self.addCleanup(temporary.cleanup)
        expected_hash = hashlib.sha256(library).hexdigest()

        for system, machine in (("Linux", "x86_64"), ("Darwin", "aarch64")):
            with self.subTest(system=system, machine=machine):
                self.assertFalse(
                    self.helper._accept_known_failure(
                        self.output,
                        system=system,
                        machine=machine,
                        distribution=distribution,
                        expected_library_sha256=expected_hash,
                    )
                )

    def test_rejects_unexpected_package_metadata_or_library(self):
        x86_library = bytearray(20)
        x86_library[:7] = b"\x7fELF\x02\x01\x01"
        x86_library[18:20] = (62).to_bytes(2, "little")
        cases = (
            {"version": "0.8.1.post1"},
            {"tag": "py3-none-manylinux2014_aarch64"},
            {"name": "another-package"},
            {"library": b"not an ELF shared library"},
            {"library": bytes(x86_library)},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                temporary, distribution, library = make_distribution(**overrides)
                self.addCleanup(temporary.cleanup)
                self.assertFalse(
                    self.helper._accept_known_failure(
                        self.output,
                        system="Linux",
                        machine="aarch64",
                        distribution=distribution,
                        expected_library_sha256=hashlib.sha256(library).hexdigest(),
                    )
                )

    def test_rejects_library_content_that_does_not_match_published_identity(self):
        temporary, distribution, _ = make_distribution()
        self.addCleanup(temporary.cleanup)
        self.assertFalse(
            self.helper._accept_known_failure(
                self.output,
                system="Linux",
                machine="aarch64",
                distribution=distribution,
            )
        )


class DockerWiring(unittest.TestCase):
    def test_checker_runs_after_sync_and_before_flare_build(self):
        dockerfile = DOCKERFILE_PATH.read_text()
        dockerignore = DOCKERIGNORE_PATH.read_text()

        self.assertTrue(docker_helper_wiring_is_valid(dockerfile, dockerignore))
        self.assertFalse(
            docker_helper_wiring_is_valid(
                dockerfile.replace("COPY check_flare_prepare_dependencies.py", "COPY missing.py"),
                dockerignore,
            )
        )


if __name__ == "__main__":
    unittest.main()