#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Prove the TTR A/B rig's argv shape without booting anything.

Two legs of one pair must differ in exactly one knob, share one image digest, and
a repin leg must move `--revision`.  This renders each leg's serve command from
the shipped recipe plus its `overrides` list, using sparkrun's own resolver when
it is importable, and prints the token diff.  Nothing is launched; no host is
touched.

Usage:
    python3 tools/ttr-ab-demo.py
    python3 tools/ttr-ab-demo.py --recipe recipes/qwen4/...yaml --flag --disable-cuda-graph
Exit: 0 every claim held, 1 a claim failed, 2 the tool could not run.
"""

from __future__ import annotations

import argparse
import difflib
import re
import shlex
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_RECIPE = "recipes/qwen4/qwen4-35b-a3b-mxfp4-fp8attn-solo-vllm.yaml"


def _sparkrun_render(recipe_path: Path, overrides: list[str]):
    """Render through sparkrun's resolver, or None when sparkrun is absent."""
    try:
        from sparkrun.core.recipe import Recipe  # type: ignore[import-not-found]
        from sparkrun.core.resolve import apply_recipe_overrides  # type: ignore[import-not-found]
    except Exception:
        return None
    recipe = Recipe.load(str(recipe_path))
    options = tuple(entry for entry in overrides if "=" in entry)
    flags = [entry for entry in overrides if "=" not in entry]
    recipe, applied = apply_recipe_overrides(options, recipe=recipe)
    chain = recipe.build_config_chain(cli_overrides=applied)
    command = recipe.render_command(chain)
    if command is None:
        return None
    return shlex.split(command) + flags


def _fallback_render(recipe_path: Path, overrides: list[str]):
    """YAML-fold render: `>` blocks, `{placeholder}` substitution from defaults."""
    text = recipe_path.read_text(encoding="utf-8")
    values: dict[str, str] = {}
    for raw in overrides:
        if "=" in raw and not raw.startswith("-"):
            key, _, value = raw.partition("=")
            values[key.strip()] = value.strip()
    flags = [entry for entry in overrides if entry.startswith("-")]
    defaults = re.search(r"^defaults:\n((?:(?:[ \t].*)?\n)+)", text, re.MULTILINE)
    if defaults:
        for line in defaults.group(1).splitlines():
            match = re.match(r"^  ([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$", line)
            if match:
                values.setdefault(match.group(1), match.group(2).strip().strip("\"'"))
    for field in ("model", "model_revision"):
        found = re.search(rf"^{field}:\s*(\S+)", text, re.MULTILINE)
        if found:
            values.setdefault(field, found.group(1))
    lines = text.splitlines()
    body: list[str] = []
    for index, line in enumerate(lines):
        if line.rstrip() == "command: >":
            for rest in lines[index + 1 :]:
                if rest.strip() and not rest[:1].isspace():
                    break
                body.append(rest.strip())
            break
    rendered = " ".join(part for part in body if part)
    rendered = re.sub(
        r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda m: values.get(m.group(1), m.group(0)),
        rendered,
    )
    return shlex.split(rendered) + flags


def _render(recipe_path: Path, overrides: list[str], mode: str):
    if mode in ("auto", "sparkrun"):
        tokens = _sparkrun_render(recipe_path, overrides)
        if tokens is not None:
            return tokens, "sparkrun"
        if mode == "sparkrun":
            raise SystemExit("ttr-ab-demo: sparkrun is not importable")
    return _fallback_render(recipe_path, overrides), "yaml-fold"


def _diff(control: list[str], treated: list[str]) -> list[str]:
    return [
        line
        for line in difflib.unified_diff(control, treated, "control", "treated", lineterm="", n=0)
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--recipe", default=DEFAULT_RECIPE)
    parser.add_argument(
        "--flag",
        default="extra_args=--disable-cuda-graph",
        help="the single knob, as an overrides entry",
    )
    parser.add_argument(
        "--repin-sha",
        default="",
        help="treated leg's model_revision; defaults to flipping the last hex digit",
    )
    parser.add_argument("--mode", choices=("auto", "sparkrun", "fold"), default="auto")
    args = parser.parse_args(argv)

    recipe_path = REPO / args.recipe
    if not recipe_path.is_file():
        sys.stderr.write(f"ttr-ab-demo: no such recipe: {recipe_path}\n")
        return 2
    text = recipe_path.read_text(encoding="utf-8")
    digest = re.search(r"^container:\s*(\S+)", text, re.MULTILINE)
    revision = re.search(r"^model_revision:\s*(\S+)", text, re.MULTILINE)
    if not digest or not revision:
        sys.stderr.write("ttr-ab-demo: the recipe needs `container:` and `model_revision:`\n")
        return 2
    sha = args.repin_sha or (
        revision.group(1)[:-1] + ("0" if revision.group(1)[-1] != "0" else "1")
    )

    control, mode = _render(recipe_path, [], args.mode)
    treated, _ = _render(recipe_path, [args.flag], mode)
    repin, _ = _render(recipe_path, [f"model_revision={sha}"], mode)

    failures: list[str] = []
    print(f"recipe:   {args.recipe}  (rendered via {mode})")
    print(f"digest:   {digest.group(1)}   [shared by every leg]")
    print(f"control:  {len(control)} tokens")
    print(f"treated:  {len(treated)} tokens, knob {args.flag!r}")
    delta = _diff(control, treated)
    print("delta:")
    for line in delta:
        print(f"  {line}")
    if not delta:
        failures.append("the treated leg is byte-identical to the control: no knob reached argv")
    knob_words = args.flag.partition("=")[2].split()
    added = [line[1:] for line in delta if line.startswith("+")]
    if added != knob_words:
        failures.append(f"the treated leg added {added}, expected {knob_words}")

    claimed = [word for word in ("--image",) if word in " ".join(control)]
    if claimed:
        failures.append("the control leg already pins an image on argv; the digest is ambiguous")
    print()
    print(f"repin:    model_revision {revision.group(1)} -> {sha}")
    repin_delta = _diff(control, repin)
    for line in repin_delta:
        print(f"  {line}")
    expected = [sha]
    if repin_delta and [line[1:] for line in repin_delta if line.startswith("+")] != expected:
        failures.append("the repin leg did not move exactly --revision")
    if not repin_delta:
        failures.append("model_revision=… did not reach the command's --revision")

    print()
    if failures:
        for failure in failures:
            sys.stderr.write(f"ttr-ab-demo: FAIL: {failure}\n")
        return 1
    print("ttr-ab-demo: ok -- one knob in argv, one digest, --revision moves with the pin")
    return 0


if __name__ == "__main__":
    sys.exit(main())
