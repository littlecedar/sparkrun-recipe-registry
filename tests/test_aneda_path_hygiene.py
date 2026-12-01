"""No live file names the Aneda fork's old checkout or doubled build root.

The fork moved twice on 2026-11-30: the tree `ds41f-4xgx10-switchless/` -> `aneda/`
-> `src/`, and the checkout `aneda-ds41f/` -> `aneda/`.  The Docker build stage
clones to `/aneda`, so COPY paths read `/aneda/src/...`; a regression to the old
`/src/aneda/` root reintroduces the doubled name the rename removed.

Prose drifts back to old names, so this guard fails naming the file.  `attic/` is
frozen provenance and stays verbatim.  The lane's artifact names
(`Dockerfile.aneda-ds41f`, the `ds41f-<sha>` image tags) are not paths and must
keep passing: only the path-shaped forms are matched here.
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: `aneda-ds41f` as a path component. A preceding `.` is the Dockerfile's name,
#: a trailing `-` is an image tag: neither is a path and neither may match.
OLD_CHECKOUT = re.compile(r"(?<![\w.-])aneda-ds41f(?![\w-])")
#: The doubled build root (`/src` clone root plus the `aneda` tree) the rename removed.
OLD_BUILD_ROOT = re.compile(r"/src/aneda/")

#: `attic/` is frozen provenance: old paths there are history, not a live pointer.
FROZEN_PREFIXES = ("attic/",)
#: This file carries the patterns themselves, so it is skipped by path, not by allowlist.
SELF = Path(__file__).resolve()

BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz", ".xz", ".zst", ".7z",
    ".whl", ".so", ".bin", ".safetensors", ".gguf", ".pt", ".onnx", ".wav", ".mp3", ".mp4", ".pyc",
})


def git(*args):
    """(returncode, stdout) for a git call; a missing git binary is a skip, never a pass."""
    try:
        r = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True)
    except (FileNotFoundError, NotADirectoryError):
        raise unittest.SkipTest("git binary not available: the tracked-file list cannot be asked")
    return r.returncode, (r.stdout or "")


def tracked_files():
    """Repo-relative paths of every tracked file. An empty answer RAISES."""
    code, out = git("ls-files")
    if code != 0:
        raise AssertionError(f"git ls-files failed ({code}): {out}")
    paths = [line for line in out.splitlines() if line]
    if not paths:
        raise AssertionError("git ls-files returned nothing: a vacuous pass is not a pass")
    return paths


def findings(root, paths):
    """`path:line: hit` for every non-exempt text file in `paths` naming an old path."""
    root = Path(root)
    if not paths:
        raise AssertionError("empty walk: nothing was scanned, so nothing is proven clean")
    hits = []
    for rel in paths:
        if rel.startswith(FROZEN_PREFIXES):
            continue
        if Path(rel).suffix.lower() in BINARY_SUFFIXES:
            continue
        path = root / rel
        if not path.is_file() or path.resolve() == SELF:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if OLD_CHECKOUT.search(line) or OLD_BUILD_ROOT.search(line):
                hits.append(f"{rel}:{n}: {line.strip()[:160]}")
    return hits


class LiveZoneIsClean(unittest.TestCase):
    def test_no_live_file_names_the_old_checkout_or_build_root(self):
        hits = findings(REPO_ROOT, tracked_files())
        self.assertEqual(hits, [], "old Aneda path in live file(s):\n" + "\n".join(hits))


class NegativeControls(unittest.TestCase):
    def test_a_planted_checkout_path_is_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "docs").mkdir()
            (Path(tmp) / "docs/a.md").write_text(
                "clone it at ~/src/aneda-ds41f before the build\n", encoding="utf-8")
            hits = findings(tmp, ["docs/a.md"])
        self.assertEqual(len(hits), 1, hits)
        self.assertTrue(hits[0].startswith("docs/a.md:1:"), hits[0])

    def test_a_planted_doubled_build_root_is_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "recipes").mkdir()
            (Path(tmp) / "recipes/Dockerfile").write_text(
                "COPY --from=build /src/aneda/engine/build/server/rank /opt/bin/\n",
                encoding="utf-8")
            hits = findings(tmp, ["recipes/Dockerfile"])
        self.assertEqual(len(hits), 1, hits)
        self.assertTrue(hits[0].startswith("recipes/Dockerfile:1:"), hits[0])

    def test_artifact_names_and_the_new_layout_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "docs.md").write_text(
                "Dockerfile.aneda-ds41f builds the arm pinned at ds41f-235c105.\n"
                "the checkout is ~/src/aneda and the code inside it is src/\n"
                "COPY --from=build /aneda/src/engine/build/server/rank /opt/bin/\n",
                encoding="utf-8")
            self.assertEqual(findings(tmp, ["docs.md"]), [])

    def test_frozen_attic_history_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "attic").mkdir()
            (Path(tmp) / "attic/frozen.md").write_text(
                "then the checkout was ~/src/aneda-ds41f\n", encoding="utf-8")
            self.assertEqual(findings(tmp, ["attic/frozen.md"]), [])

    def test_an_empty_walk_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(AssertionError):
                findings(tmp, [])


if __name__ == "__main__":
    unittest.main()
