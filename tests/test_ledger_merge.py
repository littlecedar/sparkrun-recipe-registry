"""Shared-ledger three-way merge policy and tool tests."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


def _load_tool():
    path = REPO / "tools" / "ledger-merge.py"
    spec = importlib.util.spec_from_file_location("ledger_merge_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ledger = _load_tool()


def _policy() -> dict:
    return json.loads((REPO / "tools" / "ledger-policy.json").read_text(encoding="utf-8"))


class LedgerMergeUnitTests(unittest.TestCase):
    def test_policy_allowlists_only_shared_ledgers(self) -> None:
        policy = _policy()
        self.assertEqual(ledger.classify_path("tools/recipe-census.json", policy)[0], "generated")
        self.assertEqual(
            ledger.classify_path("tools/recipe-updates-accepted.json", policy)[0],
            "structured_append",
        )
        for path in (
            "README.md",
            "recipes/ds4/README.md",
            "attic/old/ARMS-MANIFEST.md",
            "mad-science/SESSION-RECORD.md",
        ):
            with self.subTest(path=path):
                self.assertEqual(ledger.classify_path(path, policy)[0], "append_only_text")
        for path in (
            "recipes/ds4/arm.yaml",
            "autofactory/autofactory/db.py",
            "tests/test_x.py",
            "docs/NOTE.md",
            "mad-science/OTHER.md",
        ):
            with self.subTest(path=path):
                self.assertIn(ledger.classify_path(path, policy)[0], {"denied", "unknown"})

    def test_structured_accepted_list_unions_deterministically(self) -> None:
        base = json.dumps(
            {"version": 1, "accepted": [{"class": "retire", "ref": "a", "note": "base"}]}
        )
        ours = json.dumps(
            {
                "version": 1,
                "accepted": [
                    {"class": "retire", "ref": "a", "note": "base"},
                    {"class": "retire", "ref": "b"},
                ],
            }
        )
        theirs = json.dumps(
            {
                "version": 1,
                "accepted": [
                    {"class": "retire", "ref": "a", "note": "base"},
                    {"class": "retire", "ref": "c"},
                    {"class": "retire", "ref": "b"},
                ],
            }
        )
        merged = ledger.merge_structured_json(base, ours, theirs)
        document = json.loads(merged)
        self.assertEqual(document["version"], 1)
        self.assertEqual(
            [entry["ref"] for entry in document["accepted"]], ["a", "b", "c"]
        )
        self.assertEqual(merged, ledger.merge_structured_json(base, theirs, ours))

    def test_structured_edits_deletions_and_shape_changes_refuse(self) -> None:
        base = json.dumps(
            {"version": 1, "accepted": [{"class": "retire", "ref": "a", "note": "base"}]}
        )
        edited = json.dumps(
            {"version": 1, "accepted": [{"class": "retire", "ref": "a", "note": "changed"}]}
        )
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_structured_json(base, edited, base)
        deleted = json.dumps({"version": 1, "accepted": []})
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_structured_json(base, deleted, base)
        changed_version = json.dumps(
            {"version": 1, "other": "x", "accepted": [{"class": "retire", "ref": "a", "note": "base"}]}
        )
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_structured_json(base, base, changed_version)
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_structured_json("not json", base, base)

    def test_append_only_additions_survive_and_same_line_edits_refuse(self) -> None:
        base = "# Lane\n\n| recipe | note |\n|---|---|\n| a | one |\n"
        ours = base + "| b | two |\n"
        theirs = base + "| c | three |\n"
        merged = ledger.merge_text_three_way(base, ours, theirs, mode="lane_table")
        self.assertIn("| a | one |", merged)
        self.assertIn("| b | two |", merged)
        self.assertIn("| c | three |", merged)
        self.assertEqual(
            merged,
            ledger.merge_text_three_way(base, theirs, ours, mode="lane_table"),
        )
        duplicate = ledger.merge_text_three_way(base, ours, ours, mode="lane_table")
        self.assertEqual(duplicate.count("| b | two |"), 1)
        edited = base.replace("| a | one |", "| a | changed |")
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_text_three_way(base, edited, theirs, mode="lane_table")
        deleted = base.replace("| a | one |\n", "")
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_text_three_way(base, deleted, theirs, mode="lane_table")
        structural = base + "# new section\n"
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_text_three_way(base, structural, theirs, mode="lane_table")

    def test_plain_text_additions_survive_but_edits_refuse(self) -> None:
        base = "line one\nline two\n"
        merged = ledger.merge_text_three_way(
            base, base + "ours\n", base + "theirs\n"
        )
        self.assertIn("ours", merged)
        self.assertIn("theirs", merged)
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_text_three_way(base, base.replace("one", "ONE"), base + "theirs\n")

    def test_merge_path_text_refuses_code_and_unknown_paths(self) -> None:
        policy = _policy()
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_path_text("tools/registry_lib/recipe_census.py", "", "a", "b", policy)
        with self.assertRaises(ledger.LedgerMergeError):
            ledger.merge_path_text("notes/unlisted.md", "", "a", "b", policy)


class LedgerMergeTreeTests(unittest.TestCase):
    def _seed_census_repo(self, root: Path) -> None:
        (root / "tools").mkdir(parents=True)
        shutil.copy2(REPO / "tools" / "recipe-census.py", root / "tools" / "recipe-census.py")
        (root / "tools" / "ledger-policy.json").write_text(
            (REPO / "tools" / "ledger-policy.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        pkg = root / "tools" / "registry_lib"
        pkg.mkdir(parents=True, exist_ok=True)
        for name in ("__init__.py", "recipe_census.py", "recipe_index.py"):
            shutil.copy2(REPO / "tools" / "registry_lib" / name, pkg / name)
        lane = root / "recipes" / "test"
        lane.mkdir(parents=True)
        (lane / "arm.yaml").write_text(
            "model: org/Test-Model\n"
            "runtime: sglang\n"
            "served_model_name: test-model\n"
            "container: ghcr.io/example/test:latest\n",
            encoding="utf-8",
        )

    def test_generated_census_regenerates_and_verifies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._seed_census_repo(root)
            policy = ledger.load_policy(root)
            # Seed a stale/missing census and prove regeneration writes and verifies.
            census = root / "tools" / "recipe-census.json"
            census.write_text('{"stale": true}\n', encoding="utf-8")
            report = ledger.regenerate_and_verify(root, policy, stage=False)
            self.assertEqual(report["failed"], [])
            self.assertIn("tools/recipe-census.json", report["regenerated"])
            self.assertIn("tools/recipe-census.json", report["verified"])
            document = json.loads(census.read_text(encoding="utf-8"))
            self.assertEqual(document["counts"]["recipes"], 1)
            checked = subprocess.run(
                ["python3", "tools/recipe-census.py", "--check"],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_failed_verifier_keeps_the_gate_red(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "out").mkdir()
            (root / "tools").mkdir()
            policy_path = root / "tools" / "ledger-policy.json"
            policy_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "generated": [
                            {
                                "path": "out/generated.txt",
                                "regenerate": [
                                    "python3",
                                    "-c",
                                    "open('out/generated.txt','w').write('ok\\n')",
                                ],
                                "verify": ["python3", "-c", "raise SystemExit(3)"],
                            }
                        ],
                        "structured_append": [],
                        "append_only_text": [],
                        "deny": [],
                    }
                ),
                encoding="utf-8",
            )
            policy = ledger.load_policy(root)
            report = ledger.regenerate_and_verify(root, policy, stage=False)
            self.assertEqual(report["regenerated"], ["out/generated.txt"])
            self.assertEqual(report["verified"], [])
            self.assertEqual(report["failed"][0]["step"], "verify")
            self.assertEqual(report["failed"][0]["path"], "out/generated.txt")

    def test_conflicted_tree_resolves_allowlisted_and_leaves_code_alone(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git unavailable")

        def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
            proc = subprocess.run(
                ["git", "-C", str(cwd), *args],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise AssertionError(f"git {args}: {proc.stderr}")
            return proc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            git(root, "init", "-b", "main")
            git(root, "config", "user.name", "t")
            git(root, "config", "user.email", "t@local")
            (root / "recipes" / "test").mkdir(parents=True)
            readme = root / "recipes" / "test" / "README.md"
            base = "# Lane\n\n- one\n"
            readme.write_text(base, encoding="utf-8")
            (root / "code.py").write_text("x = 1\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", "base")
            git(root, "checkout", "-b", "side")
            readme.write_text(base + "- side\n", encoding="utf-8")
            (root / "code.py").write_text("x = 2\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", "side")
            git(root, "checkout", "main")
            readme.write_text(base + "- main\n", encoding="utf-8")
            (root / "code.py").write_text("x = 3\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", "main")
            proc = subprocess.run(
                ["git", "-C", str(root), "merge", "side"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            report = ledger.resolve_tree_conflicts(root, _policy())
            self.assertEqual(report["unresolved"], ["code.py"])
            self.assertIn("recipes/test/README.md", report["resolved"])
            merged = readme.read_text(encoding="utf-8")
            self.assertIn("- side", merged)
            self.assertIn("- main", merged)
            self.assertIn(
                "<<<<<<< HEAD",
                (root / "code.py").read_text(encoding="utf-8"),
            )


if __name__ == "__main__":
    unittest.main()
