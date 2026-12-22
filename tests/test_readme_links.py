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
#: A trial-probe recipe stem. Probes stay in recipes/ and lane docs, never in the root index.
ZZ_ENTRY_RE = re.compile(r"(?<![A-Za-z0-9])zz-", re.IGNORECASE)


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


def zz_entries(text: str) -> list[tuple[int, str]]:
    """(lineno, line) for every zz- trial probe mention in the customer-facing README."""
    return [
        (lineno, line)
        for lineno, line in enumerate(text.splitlines(), 1)
        if ZZ_ENTRY_RE.search(line)
    ]


def check_main_readme_no_zz(readme: Path) -> list[str]:
    """A retired/experimental zz- probe must never be indexed in the root README."""
    return [
        f"{readme.name}:{lineno}: zz- probe must not appear in the root README: {line.strip()[:80]}"
        for lineno, line in zz_entries(readme.read_text(encoding="utf-8"))
    ]


class ReadmeLinks(unittest.TestCase):
    def test_every_readme_reference_resolves(self):
        errors = []
        for name in README_FILES:
            errors += check_readme(REPO_ROOT / name)
        self.assertEqual(errors, [], "unclickable README reference(s):\n" + "\n".join(errors))

    def test_main_readme_has_no_zz_entries(self):
        errors = check_main_readme_no_zz(REPO_ROOT / "README.md")
        self.assertEqual(errors, [], "zz- entry in the root README:\n" + "\n".join(errors))


class ZzEntryNegativeControls(unittest.TestCase):
    """The zz guard fires on the root README while probe recipes stay legal elsewhere."""

    def _readme(self, tmp: str, text: str) -> Path:
        path = Path(tmp, "README.md")
        path.write_text(text, encoding="utf-8")
        return path

    def test_zz_row_in_a_lane_table_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            readme = self._readme(
                tmp,
                "# Registry\n\n## Lane\n\n"
                "| Recipe | Flags |\n|:--|:--|\n| live-arm | ✨ |\n"
                "| zz-probe-arm | 🐢 |\n",
            )
            errors = check_main_readme_no_zz(readme)
        self.assertTrue(errors and "zz-probe-arm" in errors[0], errors)

    def test_zz_mention_or_link_in_root_readme_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            readme = self._readme(
                tmp,
                "* _The `zz-` probe lives in [`attic/lane/`](attic/lane/)._\n",
            )
            errors = check_main_readme_no_zz(readme)
        self.assertTrue(errors and "zz-" in errors[0], errors)

    def test_probe_recipe_and_lane_docs_are_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "recipes" / "lane").mkdir(parents=True)
            (root / "recipes" / "lane" / "zz-probe-arm.yaml").write_text(
                "model: org/probe\n", encoding="utf-8"
            )
            (root / "recipes" / "lane" / "README.md").write_text(
                "# Lane\n\n`zz-probe-arm.yaml` is a trial probe.\n", encoding="utf-8"
            )
            readme = self._readme(tmp, "# Registry\n\n| live-arm | ✨ |\n")
            errors = check_main_readme_no_zz(readme)
        self.assertEqual(errors, [])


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
