"""`tools/skill-cites.py`: a skill's `path:line` claims must still be true.

Why.  A skill is prose with line-number pointers; the tree moves under it.  This
test plants each failure the tool exists to catch -- a shifted line, a deleted
file, a broken frontmatter, a verb the CLI never had, and a wrong anchor on a
real line -- and proves `--fix` rewrites only the one shift whose anchor is
unambiguous.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "skill-cites.py"

FRONT = '---\nname: alpha\ndescription: "fixture skill"\n---\n\n'


def module() -> str:
    return (
        '"""fixture module"""\n'
        "\n"
        "def target_function():\n"
        "    return 1\n"
        "\n"
        "\n"
        "def other_function():\n"
        "    return 2\n"
        "\n"
        "\n"
        "def dup_one():\n"
        "    return 3\n"
        "\n"
        "\n"
        "def dup_two():\n"
        "    return 4\n"
    )


class SkillCites(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.repo = root / "repo"
        self.skill_dir = root / "skills" / "alpha"
        self.bin = root / "bin"
        self.empty_bin = root / "empty-bin"
        self.extra = root / "ext"
        (self.repo / "pkg").mkdir(parents=True)
        (self.extra / "lib").mkdir(parents=True)
        self.skill_dir.mkdir(parents=True)
        self.bin.mkdir()
        self.empty_bin.mkdir()
        (self.repo / "pkg" / "mod.py").write_text(module(), encoding="utf-8")
        fake = self.bin / "sparkrun"
        fake.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' 'Usage: sparkrun <command>' 'Commands:' '  status' '  queue' '  receipts'\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def skill(self, body: str, name: str = "alpha") -> Path:
        path = self.skill_dir / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(FRONT + body, encoding="utf-8")
        return path

    def run_tool(self, *args: str, path: str | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PATH"] = path or self.empty_bin
        return subprocess.run(
            [sys.executable, str(TOOL), "--repo", str(self.repo), "--json",
             *args, str(self.skill_dir)],
            capture_output=True, text=True, env=env, cwd=str(REPO),
        )

    def payload(self, out: subprocess.CompletedProcess) -> dict:
        self.assertTrue(out.stdout.strip(), out.stderr)
        return json.loads(out.stdout)

    def test_correct_cite_passes(self) -> None:
        self.skill("`target_function` (`pkg/mod.py:3`).\n")
        out = self.run_tool()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        data = self.payload(out)
        self.assertTrue(data["ok"])
        cite = data["skills"][0]["cites"][0]
        self.assertEqual(cite["status"], "ok")
        self.assertEqual(cite["resolved"], "def target_function():")

    def test_shifted_by_two_is_drift(self) -> None:
        self.skill("`target_function` (`pkg/mod.py:5`).\n")
        out = self.run_tool()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        cite = self.payload(out)["skills"][0]["cites"][0]
        self.assertEqual(cite["status"], "drift")
        self.assertIn("anchor is at line 3", cite["detail"])

    def test_deleted_file_is_missing(self) -> None:
        self.skill("`target_function` (`pkg/gone.py:1`).\n")
        out = self.run_tool()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        cite = self.payload(out)["skills"][0]["cites"][0]
        self.assertEqual(cite["status"], "missing")
        self.assertIn("file not found under:", cite["detail"])

    def test_bad_frontmatter_fails(self) -> None:
        path = self.skill_dir / "SKILL.md"
        path.write_text("---\nname: alpha\n---\n\n`target_function` (`pkg/mod.py:3`).\n",
                        encoding="utf-8")
        out = self.run_tool()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        skill = self.payload(out)["skills"][0]
        self.assertEqual(skill["frontmatter"], "error")
        self.assertIn("no description", skill["frontmatter_detail"])

    def test_nonexistent_sparkrun_verb_fails(self) -> None:
        self.skill("Run `sparkrun bogus-verb`.\n")
        out = self.run_tool(path=str(self.bin))
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        cli = self.payload(out)["skills"][0]["cli"]
        self.assertEqual(cli[0]["verb"], "bogus-verb")
        self.assertEqual(cli[0]["status"], "drift")

    def test_known_sparkrun_verb_passes(self) -> None:
        self.skill("Run `sparkrun status`.\n")
        out = self.run_tool(path=str(self.bin))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        cli = self.payload(out)["skills"][0]["cli"]
        self.assertEqual(cli[0]["status"], "ok")

    def test_absent_binary_is_skipped_not_passed_silently(self) -> None:
        self.skill("Run `sparkrun status`.\n")
        out = self.run_tool(path=str(self.empty_bin))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        data = self.payload(out)
        self.assertEqual(data["skills"][0]["cli"][0]["status"], "skipped")
        self.assertEqual(data["skipped_cli"], ["sparkrun"])

    def test_retired_autofactory_verbs_are_not_checked(self) -> None:
        """The legacy autofactory CLI retires with its package; only sparkrun is checked."""
        self.skill("Run `autofactory bogus-verb`.\n")
        out = self.run_tool(path=str(self.bin))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.payload(out)["skills"][0]["cli"], [])

    def test_wrong_anchor_on_a_real_line_fails(self) -> None:
        """The negative control: the line exists, the named anchor does not."""
        self.skill("`wrong_anchor` (`pkg/mod.py:3`).\n")
        out = self.run_tool()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        cite = self.payload(out)["skills"][0]["cites"][0]
        self.assertEqual(cite["status"], "drift")
        self.assertIn("anchor not at the cited line", cite["detail"])

    def test_help_documents_the_literal_anchor_rule(self) -> None:
        out = subprocess.run([sys.executable, str(TOOL), "--help"],
                             capture_output=True, text=True, cwd=str(REPO))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("literal token", out.stdout)
        self.assertIn("schematic", out.stdout)

    def test_extra_root_resolves_a_foreign_cite(self) -> None:
        (self.extra / "lib" / "mod.py").write_text("\ndef foreign_target():\n    return 9\n",
                                                    encoding="utf-8")
        self.skill("`foreign_target` (`lib/mod.py:2`).\n")
        out = self.run_tool("--extra-root", str(self.extra))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        data = self.payload(out)
        cite = data["skills"][0]["cites"][0]
        self.assertEqual(cite["status"], "ok")
        self.assertEqual(cite["root"], str(self.extra.resolve()))
        self.assertEqual(data["by_root"][str(self.extra.resolve())], 1)

    def test_first_root_that_contains_the_path_wins(self) -> None:
        (self.extra / "pkg").mkdir(parents=True)
        (self.extra / "pkg" / "mod.py").write_text("def foreign():\n    return 9\n",
                                                   encoding="utf-8")
        self.skill("`target_function` (`pkg/mod.py:3`).\n")
        out = self.run_tool("--extra-root", str(self.extra))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        cite = self.payload(out)["skills"][0]["cites"][0]
        self.assertEqual(cite["root"], str(self.repo.resolve()))

    def test_missing_cite_lists_every_searched_root(self) -> None:
        self.skill("`target` (`nowhere/file.py:1`).\n")
        out = self.run_tool("--extra-root", str(self.extra))
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        cite = self.payload(out)["skills"][0]["cites"][0]
        self.assertEqual(cite["status"], "missing")
        self.assertIn(str(self.repo.resolve()), cite["detail"])
        self.assertIn(str(self.extra.resolve()), cite["detail"])
        self.assertEqual(cite["searched_roots"], [str(self.repo.resolve()),
                                                  str(self.extra.resolve())])

    def test_self_reference_must_match_frontmatter(self) -> None:
        self.skill("See `skill://someone-else`.\n")
        out = self.run_tool()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        ref = self.payload(out)["skills"][0]["selfrefs"][0]
        self.assertEqual(ref["status"], "drift")

    def test_fix_rewrites_the_unambiguous_shift(self) -> None:
        path = self.skill("`target_function` (`pkg/mod.py:5`).\n")
        out = self.run_tool("--fix")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        data = self.payload(out)
        self.assertEqual(len(data["fixes"]), 1)
        self.assertEqual(data["fixes"][0]["old"], "pkg/mod.py:5")
        self.assertEqual(data["fixes"][0]["new"], "pkg/mod.py:3")
        self.assertIn("pkg/mod.py:3", path.read_text(encoding="utf-8"))
        self.assertNotIn("pkg/mod.py:5", path.read_text(encoding="utf-8"))

    def test_fix_refuses_an_ambiguous_anchor(self) -> None:
        body = "`dup` (`pkg/mod.py:16`).\n"
        # Two identical tokens, each outside the +/-3 window of the cite.
        lines = [f"# pad {n}" for n in range(1, 31)]
        lines[2] = "def dup():"
        lines[29] = "def dup():"
        (self.repo / "pkg" / "mod.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        path = self.skill(body)
        before = path.read_text(encoding="utf-8")
        out = self.run_tool("--fix")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        data = self.payload(out)
        self.assertEqual(data["fixes"], [])
        self.assertEqual(path.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
