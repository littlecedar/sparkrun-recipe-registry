# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Validate the preparation environment without masking dependency conflicts."""

from __future__ import annotations

import hashlib
import importlib.metadata
import platform
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

PACKAGE_NAME = "nvidia-cusparselt-cu13"
PACKAGE_VERSION = "0.8.1"
WHEEL_TAG = "py3-none-manylinux2014_sbsa"
LIBRARY_PATH = PurePosixPath("nvidia/cusparselt/lib/libcusparseLt.so.0")
LIBRARY_SHA256 = "fbb03bbf8d2238670f24256c5452281c2a660162899b838bb4d0cc06dad027df"
MACHINE_AARCH64 = 183
PLATFORM_DIAGNOSTIC = (
    "The package `nvidia-cusparselt-cu13` was built for a different platform"
)
CHECKED_LINE = re.compile(r"Checked \d+ packages? in \d+(?:\.\d+)?(?:ns|µs|ms|s)")
USING_LINE = re.compile(r"Using Python \S+ environment at: .+")


def _has_only_platform_diagnostic(output: str) -> bool:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return False

    diagnostic_count = 0
    checked_count = 0
    found_count = 0
    using_count = 0
    for line in lines:
        if line == PLATFORM_DIAGNOSTIC:
            diagnostic_count += 1
        elif line == "Found 1 incompatibility":
            found_count += 1
        elif CHECKED_LINE.fullmatch(line):
            checked_count += 1
        elif USING_LINE.fullmatch(line):
            using_count += 1
        else:
            return False

    return (
        diagnostic_count == checked_count == found_count == 1
        and using_count <= 1
    )


def _matches_published_artifact(
    distribution: importlib.metadata.Distribution | None,
    expected_library_sha256: str = LIBRARY_SHA256,
) -> bool:
    if distribution is None:
        return False

    try:
        if distribution.metadata.get("Name") != PACKAGE_NAME:
            return False
        if distribution.version != PACKAGE_VERSION:
            return False

        wheel_metadata = distribution.read_text("WHEEL")
        if wheel_metadata is None:
            return False
        tags = [
            line.removeprefix("Tag: ")
            for line in wheel_metadata.splitlines()
            if line.startswith("Tag: ")
        ]
        if tags != [WHEEL_TAG]:
            return False

        files = distribution.files
        if files is None or LIBRARY_PATH not in files:
            return False
        library = Path(distribution.locate_file(LIBRARY_PATH))
        if library.is_symlink() or not library.is_file():
            return False
        payload = library.read_bytes()
    except (OSError, TypeError, ValueError):
        return False

    return (
        hashlib.sha256(payload).hexdigest() == expected_library_sha256
        and len(payload) >= 20
        and payload[:4] == b"\x7fELF"
        and payload[4:6] == b"\x02\x01"
        and int.from_bytes(payload[18:20], "little") == MACHINE_AARCH64
    )


def _accept_known_failure(
    output: str,
    *,
    system: str,
    machine: str,
    distribution: importlib.metadata.Distribution | None,
    expected_library_sha256: str = LIBRARY_SHA256,
) -> bool:
    return (
        system == "Linux"
        and machine == "aarch64"
        and _has_only_platform_diagnostic(output)
        and _matches_published_artifact(distribution, expected_library_sha256)
    )


def _write_output(stdout: str, stderr: str) -> None:
    if stdout:
        sys.stdout.write(stdout)
    if stderr:
        sys.stderr.write(stderr)


def main() -> int:
    result = subprocess.run(
        ["uv", "pip", "check", "--python", sys.executable],
        check=False,
        capture_output=True,
        text=True,
    )
    output = result.stdout + result.stderr

    if result.returncode == 0:
        _write_output(result.stdout, result.stderr)
        return 0

    distribution = None
    if platform.system() == "Linux" and platform.machine() == "aarch64":
        try:
            distribution = importlib.metadata.distribution(PACKAGE_NAME)
        except importlib.metadata.PackageNotFoundError:
            pass

    if _accept_known_failure(
        output,
        system=platform.system(),
        machine=platform.machine(),
        distribution=distribution,
    ):
        _write_output(result.stdout, result.stderr)
        print(
            "Accepted the verified cuSPARSELt 0.8.1 ARM64 wheel-tag diagnostic.",
            file=sys.stderr,
        )
        return 0

    _write_output(result.stdout, result.stderr)
    return result.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())