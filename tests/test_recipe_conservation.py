"""`tools/recipe-conservation.py` must refuse a recipe added without a ranked retirement.

Why: the registry has a size budget, and an arm may leave only when the ranked list
proposed it.  Each class here is proved to fire on a real git repository, because the
tool's whole input is a diff: a fixture that mocked the diff would prove nothing.
The frozen `.scratch/storage/retire-<base>.json` stands in for the ranking tool, so
no test needs a database or a live fleet; one test still pins the subprocess CLI the
real tool consumes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "recipe-conservation.py"

# The contract with the sibling tool: argv in, one JSON document out.
STUB = """\
import json, sys
open("retire-argv.txt", "w").write(" ".join(sys.argv[1:]))
print(json.dumps({"schema": 1, "arms": [{"path": "recipes/alpha/two.yaml"}]}))
"""


def env() -> dict[str, str]:
    """The caller's shell may carry GIT_* for another repository; the fixture must not."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, env=env())


class Conservation(unittest.TestCase):
    def setUp(self):
        if not shutil.which("git"):
            self.skipTest("git not on PATH")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        (self.root / "tools").mkdir(parents=True)
        shutil.copy2(TOOL, self.root / "tools" / "recipe-conservation.py")
        run(["git", "init", "-q", str(self.root)], self.root)
        self.write("recipes/alpha/one.yaml", "model: one\n")
        self.write("recipes/alpha/two.yaml", "model: two\n")
        self.write("README.md", "# Fixture\n")
        self.commit("Seed the fixture registry")
        self.base = self.rev("HEAD")

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message: str) -> None:
        run(["git", "-C", str(self.root), "add", "-A"], self.root)
        run(["git", "-C", str(self.root), "-c", "user.email=gate@example.invalid",
             "-c", "user.name=gate", "commit", "-qm", message], self.root)

    def rev(self, ref: str) -> str:
        return run(["git", "-C", str(self.root), "rev-parse", ref], self.root).stdout.strip()

    def move_to_attic(self, arm: str = "two") -> None:
        (self.root / "attic/alpha").mkdir(parents=True, exist_ok=True)
        out = run(["git", "-C", str(self.root), "mv", f"recipes/alpha/{arm}.yaml",
                   f"attic/alpha/{arm}.yaml"], self.root)
        self.assertEqual(out.returncode, 0, out.stderr)

    def freeze(self, *recipe_paths: str) -> None:
        """The untracked frozen list the tool reads instead of re-running retire-select."""
        self.write(f".scratch/storage/retire-{self.base}.json",
                   json.dumps({"schema": 1,
                               "arms": [{"path": p} for p in recipe_paths]}))

    def conservation(self, *extra: str) -> subprocess.CompletedProcess:
        return run([sys.executable, "-B",
                    str(self.root / "tools/recipe-conservation.py"),
                    "--base", self.base, *extra], self.root)

    def test_an_added_recipe_with_no_retirement_is_red(self):
        self.write("recipes/alpha/three.yaml", "model: three\n")
        self.commit("Add a recipe and retire nothing")
        out = self.conservation()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("added 1 recipe(s) but retired 0", out.stderr)
        self.assertIn("recipes/alpha/three.yaml", out.stderr)

    def test_a_retirement_the_list_never_proposed_is_red(self):
        self.write("recipes/alpha/three.yaml", "model: three\n")
        self.move_to_attic("two")
        self.commit("Add one recipe and retire an unranked arm")
        self.freeze("recipes/alpha/one.yaml")
        out = self.conservation()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("not on the ranked list", out.stderr)
        self.assertIn("recipes/alpha/two.yaml", out.stderr)

    def test_an_added_recipe_with_a_ranked_retirement_is_green(self):
        self.write("recipes/alpha/three.yaml", "model: three\n")
        self.move_to_attic("two")
        self.commit("Trade an arm the list proposed for a new recipe")
        self.freeze("recipes/alpha/two.yaml")
        out = self.conservation()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("added 1, retired 1", out.stdout)

    def test_an_attic_rename_alone_is_green(self):
        self.move_to_attic("two")
        self.commit("Retire an arm the list proposed")
        self.freeze("recipes/alpha/two.yaml")
        out = self.conservation()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("added 0, retired 1", out.stdout)

    def test_a_doc_only_change_is_green_without_a_ranked_list(self):
        self.write("README.md", "# Fixture\n\nEdited\n")
        self.commit("Edit the fixture docs only")
        out = self.conservation()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("no recipe added or retired", out.stdout)

    def test_a_retirement_leaving_its_readme_row_is_red(self):
        self.write(
            "README.md",
            "# Fixture\n\n| Recipe | Flags |\n|:--|:--|\n"
            "| one | x |\n| two | y |\n",
        )
        self.move_to_attic("two")
        self.commit("Retire two but leave its README row")
        self.freeze("recipes/alpha/two.yaml")
        out = self.conservation()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("README.md", out.stderr)
        self.assertIn("recipes/alpha/two.yaml", out.stderr)
        self.assertIn("| two | y |", (self.root / "README.md").read_text())

    def test_fix_readme_removes_only_the_retired_row(self):
        self.write(
            "README.md",
            "# Fixture\n\n| Recipe | Flags |\n|:--|:--|\n"
            "| one | x |\n| two | y |\n",
        )
        self.move_to_attic("two")
        self.commit("Retire two with a stale README row")
        self.freeze("recipes/alpha/two.yaml")
        out = self.conservation("--fix-readme")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        readme = (self.root / "README.md").read_text()
        self.assertNotIn("| two | y |", readme)
        self.assertIn("| one | x |", readme)
        self.assertIn("removed 1 stale README line", out.stdout)

    def test_a_deleted_recipe_with_no_attic_copy_is_red(self):
        out = run(["git", "-C", str(self.root), "rm", "-q", "recipes/alpha/two.yaml"],
                  self.root)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.commit("Delete an arm instead of retiring it")
        out = self.conservation()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("no attic/ copy", out.stderr)
        self.assertIn("recipes/alpha/two.yaml", out.stderr)

    def test_a_missing_ranked_list_cannot_run_instead_of_passing(self):
        self.move_to_attic("two")
        self.commit("Retire an arm with no frozen list and no retire-select")
        out = self.conservation()
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("CANNOT RUN", out.stderr)
        self.assertIn("tools/retire-select.py is missing", out.stderr)

    def test_a_list_without_arms_cannot_run_instead_of_passing(self):
        self.move_to_attic("two")
        self.commit("Retire an arm against a document that is not the ranked list")
        self.write(f".scratch/storage/retire-{self.base}.json",
                   json.dumps({"schema": 1, "lanes": ["alpha"]}))
        out = self.conservation()
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("CANNOT RUN", out.stderr)
        self.assertIn("`arms`", out.stderr)

    def test_a_stem_is_not_an_arm_identity(self):
        self.write("recipes/alpha/three.yaml", "model: three\n")
        self.move_to_attic("two")
        self.commit("Trade an arm the list names only by stem")
        self.write(f".scratch/storage/retire-{self.base}.json",
                   json.dumps({"schema": 1, "arms": [{"path": "two.yaml"}]}))
        out = self.conservation()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("not on the ranked list", out.stderr)

    def test_a_shallow_checkout_uses_the_given_base(self):
        """CI checks out the merge commit depth=1 and fetches the base depth=1."""
        self.write("recipes/alpha/three.yaml", "model: three\n")
        self.move_to_attic("two")
        self.commit("Trade an arm the list proposed")
        run(["git", "-C", str(self.root), "config", "uploadpack.allowAnySHA1InWant", "true"],
            self.root)
        clone = Path(self._tmp.name) / "shallow"
        out = run(["git", "clone", "-q", "--depth=1", f"file://{self.root}", str(clone)],
                  self.root)
        self.assertEqual(out.returncode, 0, out.stderr)
        out = run(["git", "-C", str(clone), "fetch", "-q", "--depth=1", "origin", self.base],
                  self.root)
        self.assertEqual(out.returncode, 0, out.stderr)
        frozen = clone / ".scratch" / "storage" / f"retire-{self.base}.json"
        frozen.parent.mkdir(parents=True)
        frozen.write_text(
            json.dumps({"schema": 1, "arms": [{"path": "recipes/alpha/two.yaml"}]}),
            encoding="utf-8")
        out = run([sys.executable, "-B", str(clone / "tools/recipe-conservation.py"),
                   "--base", self.base], clone)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("shallow", out.stdout)
        self.assertIn("added 1, retired 1", out.stdout)

    def test_the_subprocess_call_is_the_documented_cli(self):
        """CI has no frozen file, so the fallback must call `--json --now <base time> --base`."""
        self.write("tools/retire-select.py", STUB)
        self.move_to_attic("two")
        self.commit("Retire an arm and let the ranking tool rank it")
        out = self.conservation()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        argv = (self.root / "retire-argv.txt").read_text(encoding="utf-8")
        self.assertIn("--json", argv)
        self.assertIn(f"--base {self.base}", argv)
        when = run(["git", "-C", str(self.root), "show", "-s", "--format=%cI",
                    self.base], self.root).stdout.strip()
        self.assertIn(f"--now {when}", argv)


if __name__ == "__main__":
    unittest.main()
