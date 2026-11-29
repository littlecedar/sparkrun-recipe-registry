"""Guards for README references: every path is clickable, no host-private path is the only pointer.

Run:
    uv run python -B -m unittest tests.test_readme_links -v

Stdlib-only, no network, like every other guard here.

Why this file exists.  A README is the tree's front door, and a reader on GitHub has no
access to our machines.  A relative link to a missing file is a dead click; a bare
`~/benchmarks/run.json` is a pointer that only exists on the workstation that wrote it.
The rule in AGENTS.md ("A README reference must be clickable") is what this file enforces:
link targets resolve in the checkout, and a host-private path appears only inside a
markdown link target.

The negative controls are the point: a broken link and a bare private path must each fail
on the same helper the live check uses, or the guard is decoration.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: READMEs checked, relative to REPO_ROOT. Add a lane README path here to point the same
#: two checks at it -- check_readme() already accepts any README path.
README_FILES = ["README.md"]

SKIP_SCHEMES = ("http://", "https://", "mailto:")
LINK_RE = re.compile(r"\]\(([^)\s]+)\)")
#: A host-private path prefix. Only permitted inside a `](...)` link target.
PRIVATE_RE = re.compile(r"(?<![A-Za-z0-9_./~-])(~/|\.scratch/|/mnt/|/cache/)")


def markdown_links(text: str) -> list[tuple[int, str]]:
    """(lineno, target) for every `](target)` link in text."""
    return [(lineno, m.group(1))
            for lineno, line in enumerate(text.splitlines(), 1)
            for m in LINK_RE.finditer(line)]


def private_refs(text: str) -> list[tuple[int, str]]:
    """(lineno, ref) for each host-private path not inside a markdown link target."""
    out = []
    for lineno, line in enumerate(text.splitlines(), 1):
        spans = [(m.start(1), m.end(1)) for m in LINK_RE.finditer(line)]
        for m in PRIVATE_RE.finditer(line):
            if any(start <= m.start() < end for start, end in spans):
                continue
            out.append((lineno, m.group(1)))
    return out


def check_readme(readme: Path) -> list[str]:
    """Every failing reference in one README, as messages naming file:line."""
    text = readme.read_text(encoding="utf-8")
    errors = []
    for lineno, target in markdown_links(text):
        if target.startswith(SKIP_SCHEMES) or target.startswith("#"):
            continue
        path = target.split("#", 1)[0]
        if not path:
            continue
        if not (readme.parent / path).exists():
            errors.append(f"{readme.name}:{lineno}: link target does not exist: {target}")
    for lineno, ref in private_refs(text):
        errors.append(f"{readme.name}:{lineno}: host-private path is the only pointer: {ref}")
    return errors


class ReadmeLinks(unittest.TestCase):
    def test_every_readme_reference_resolves(self):
        errors = []
        for name in README_FILES:
            errors += check_readme(REPO_ROOT / name)
        self.assertEqual(errors, [], "unclickable README reference(s):\n" + "\n".join(errors))


class NegativeControls(unittest.TestCase):
    """The check must fire on a broken link and a bare private path, and pass a good link."""

    def _readme(self, tmp: str, text: str) -> Path:
        path = Path(tmp, "README.md")
        path.write_text(text, encoding="utf-8")
        return path

    def test_broken_relative_link_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_readme(self._readme(tmp, "[missing](missing.md)\n"))
        self.assertTrue(any("does not exist" in e for e in errors), errors)

    def test_bare_private_path_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_readme(self._readme(tmp, "Receipt at `~/benchmarks/run.json`.\n"))
        self.assertTrue(any("host-private" in e for e in errors), errors)

    def test_good_link_passes_and_a_private_link_target_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "lane.md").write_text("# Lane\n")
            errors = check_readme(self._readme(
                tmp, "See [the lane](lane.md) and [ext](https://example.com/x) and [top](#intro).\n"))
            self.assertEqual(errors, [])
            # The private path inside a link target is the tracked-doc pointer the rule allows.
            allowed = check_readme(self._readme(tmp, "See [lane](lane.md#receipt-~/x).\n"))
            self.assertEqual(allowed, [])


if __name__ == "__main__":
    unittest.main()
