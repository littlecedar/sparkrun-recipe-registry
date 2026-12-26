#!/usr/bin/env python3
"""Update or verify the single flare-glp runtime image pin.

``flare-glp/pin.json`` is the canonical runtime pin. This tool rewrites every
active ``runtime: flare-glp`` recipe's ``container:`` line, refreshes the
checked-in recipe census, and replaces serving-image digest anchors in the
active Flare-GLP documentation. ``--check`` fails if any of those disagree with
the pin or if ``pin.json`` disagrees with the Dockerfile defaults or the proxy
source tree.

Usage:
    python3 tools/repin-flare-glp.py --image ghcr.io/littlecedar/littlecedar-flare@sha256:<64hex>
    python3 tools/repin-flare-glp.py --check

Stdlib only, no network.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

IMAGE_RE = re.compile(r"^ghcr\.io/littlecedar/littlecedar-flare@sha256:([0-9a-f]{64})$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
ANCHOR_RE = re.compile(r"ghcr\.io/littlecedar/littlecedar-flare@sha256:[0-9a-f]{6,64}")
DOC_ANCHORS = (
    Path("recipes/ds4/README.md"),
    Path("recipes/mistral/README.md"),
    Path("recipes/muse/README.md"),
    Path("recipes/ds4/LITTLECEDAR-HYPERFLARE-GLP.md"),
)
REQUIRED_PIN_KEYS = ("image", "build_tag", "flare_repo", "flare_ref", "proxy_source", "proxy_revision")


def proxy_revision(source: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if any(part in {"target", ".git"} for part in rel.parts) or path.is_dir():
            continue
        if path.is_symlink():
            digest.update(rel.as_posix().encode() + b"\0L" + path.readlink().as_posix().encode() + b"\0")
        elif path.is_file():
            digest.update(rel.as_posix().encode() + b"\0F")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def normalize_image(value: str) -> str:
    value = value.strip()
    if DIGEST_RE.fullmatch(value):
        return "ghcr.io/littlecedar/littlecedar-flare@sha256:" + value
    if IMAGE_RE.fullmatch(value):
        return value
    raise SystemExit(
        "image must be ghcr.io/littlecedar/littlecedar-flare@sha256:<64 lowercase hex> "
        "or a bare 64-hex digest"
    )


def active_recipes(repo: Path) -> list[Path]:
    found = []
    for path in sorted(repo.glob("recipes/*/*.yaml")):
        text = path.read_text(encoding="utf-8")
        if re.search(r"(?m)^runtime:\s*[\"']?flare-glp[\"']?\s*$", text):
            found.append(path)
    return found


def recipe_container(text: str) -> str:
    match = re.search(r"(?m)^container:\s*[\"']?([^\"'\s#]+)[\"']?\s*$", text)
    return match.group(1) if match else ""


def set_recipe_container(text: str, image: str) -> str:
    updated, count = re.subn(
        r"(?m)^(container:\s*)[\"']?[^\"'\s#]+[\"']?\s*$",
        lambda match: match.group(1) + image,
        text,
        count=1,
    )
    if count != 1:
        raise SystemExit("recipe has no top-level container line")
    return updated


def load_pin(repo: Path) -> dict:
    pin_path = repo / "flare-glp" / "pin.json"
    try:
        pin = json.loads(pin_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot read {pin_path}: {exc}")
    if not isinstance(pin, dict):
        raise SystemExit("pin.json must be a JSON object")
    missing = [key for key in REQUIRED_PIN_KEYS if key not in pin]
    if missing:
        raise SystemExit("pin.json missing keys: " + ", ".join(missing))
    for key in REQUIRED_PIN_KEYS:
        if not isinstance(pin[key], str):
            raise SystemExit(f"pin.json {key} must be a string")
    if not IMAGE_RE.fullmatch(pin["image"]):
        raise SystemExit("pin.json image must be ghcr.io/littlecedar/littlecedar-flare@sha256:<64hex>")
    if not pin["build_tag"]:
        raise SystemExit("pin.json build_tag must not be empty")
    if not pin["flare_repo"].startswith(("https://", "http://")):
        raise SystemExit("pin.json flare_repo must be an HTTP(S) Git URL")
    if not SHA40_RE.fullmatch(pin["flare_ref"]):
        raise SystemExit("pin.json flare_ref must be a full lowercase 40-hex commit SHA")
    source = repo / pin["proxy_source"]
    if not source.is_dir():
        raise SystemExit(f"pin.json proxy_source is not a directory: {source}")
    if not pin["proxy_revision"].startswith("sha256:"):
        raise SystemExit("pin.json proxy_revision must be sha256:<digest>")
    actual = proxy_revision(source)
    if actual != pin["proxy_revision"]:
        raise SystemExit(
            f"pin.json proxy_revision is stale: expected {actual}, pinned {pin['proxy_revision']}"
        )
    dockerfile = (repo / "flare-glp" / "Dockerfile").read_text(encoding="utf-8")
    for name, value in (
        ("FLARE_REPO", pin["flare_repo"]),
        ("FLARE_REF", pin["flare_ref"]),
        ("PROXY_REVISION", pin["proxy_revision"]),
    ):
        match = re.search(rf"(?m)^ARG {name}=(\S+)\s*$", dockerfile)
        if match is None:
            raise SystemExit(f"flare-glp/Dockerfile has no ARG {name}")
        if match.group(1) != value:
            raise SystemExit(
                f"flare-glp/Dockerfile ARG {name}={match.group(1)} disagrees with pin.json ({value})"
            )
    return pin


def check_repo(repo: Path, pin: dict) -> list[str]:
    image = pin["image"]
    problems: list[str] = []
    recipes = active_recipes(repo)
    if not recipes:
        problems.append("no active runtime: flare-glp recipes found")
    for path in recipes:
        container = recipe_container(path.read_text(encoding="utf-8"))
        if container != image:
            problems.append(f"{path.relative_to(repo)} container={container or '<missing>'} != {image}")

    census_path = repo / "tools" / "recipe-census.json"
    try:
        census = json.loads(census_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"tools/recipe-census.json unreadable: {exc}")
    else:
        by_path = {entry.get("path"): entry for entry in census.get("recipes", []) if isinstance(entry, dict)}
        for path in recipes:
            rel = path.relative_to(repo).as_posix()
            entry = by_path.get(rel)
            if entry is None:
                problems.append(f"tools/recipe-census.json missing {rel}")
            elif entry.get("container") != image:
                problems.append(
                    f"tools/recipe-census.json {rel} container={entry.get('container') or '<missing>'} != {image}"
                )

    for rel in DOC_ANCHORS:
        path = repo / rel
        if not path.is_file():
            problems.append(f"missing documentation anchor file {rel}")
            continue
        text = path.read_text(encoding="utf-8")
        if image not in text:
            problems.append(f"{rel} does not record the pinned image {image}")
    return problems


def update_census(repo: Path, pin: dict) -> None:
    census_path = repo / "tools" / "recipe-census.json"
    previous = {}
    try:
        previous = json.loads(census_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from registry_lib.recipe_census import CENSUS_PATH, build_census, census_text  # noqa: E402

    source_commit = str(previous.get("source_commit") or "") if isinstance(previous, dict) else ""
    document = build_census(repo, source_commit=source_commit)
    expected_counts = len(active_recipes(repo))
    census_recipes = [entry for entry in document.get("recipes", []) if entry.get("runtime") == "flare-glp"]
    if len([entry for entry in census_recipes if entry.get("status") == "shipped"]) != expected_counts:
        raise SystemExit("recipe census does not report the expected number of active flare-glp recipes")
    (repo / CENSUS_PATH).write_text(census_text(document), encoding="utf-8")


def update_repo(repo: Path, pin: dict, previous_image: str = "") -> None:
    image = pin["image"]
    for path in active_recipes(repo):
        text = path.read_text(encoding="utf-8")
        updated = set_recipe_container(text, image)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            print(f"updated {path.relative_to(repo)}")
    update_census(repo, pin)
    for rel in DOC_ANCHORS:
        path = repo / rel
        if not path.is_file():
            raise SystemExit(f"missing documentation anchor file {rel}")
        text = path.read_text(encoding="utf-8")
        updated = text
        if previous_image and previous_image != image:
            updated = updated.replace(previous_image, image)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            print(f"updated {rel}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--image", help="New serving image reference or bare sha256 digest")
    parser.add_argument("--check", action="store_true", help="Fail if pin, recipes, census, or docs disagree")
    args = parser.parse_args(argv)
    repo = Path(args.repo).expanduser().resolve()
    pin_path = repo / "flare-glp" / "pin.json"

    previous_image = ""
    if args.image:
        if args.check:
            parser.error("--image and --check are mutually exclusive")
        pin = json.loads(pin_path.read_text(encoding="utf-8"))
        previous_image = str(pin.get("image") or "")
        pin["image"] = normalize_image(args.image)
        pin_path.write_text(json.dumps(pin, indent=2) + "\n", encoding="utf-8")
        print(f"updated flare-glp/pin.json image={pin['image']}")

    pin = load_pin(repo)
    if args.check:
        problems = check_repo(repo, pin)
        if problems:
            for problem in problems:
                print(f"repin-flare-glp: {problem}", file=sys.stderr)
            return 1
        print(f"repin-flare-glp: all flare-glp pins match {pin['image']}")
        return 0

    update_repo(repo, pin, previous_image)
    problems = check_repo(repo, pin)
    if problems:
        for problem in problems:
            print(f"repin-flare-glp: {problem}", file=sys.stderr)
        return 1
    print(f"repin-flare-glp: repinned to {pin['image']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
