"""Guards for `recipes/ds4/ANEDA-WEIGHTLESS-PICOM.md`.

The doc states every configuration option's engine/front/launcher default and the
`file:line` that carries it, plus the two recipes' shipped values. This test
parses the doc's seven-column tables and checks them against the tracked
defaults fixture and the recipe text. It is the CI half of
`tools/aneda-doc-defaults.py`: the fixture is the source of truth, so the engine
tree is not needed here.

The negative controls are the point: a wrong shipped value and a wrong default
must both be reported, naming the option. A guard that cannot fail proves
nothing.

Run:
    uv run python -B -m unittest tests.test_aneda_doc -v
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from tests.test_aneda_twins import _folded_env
from tests.test_ds4_recipes import Recipe, _block, _section, _strip_comment_lines
from tests.test_tracked_address_hygiene import ADDRESS, HOST

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC = REPO_ROOT / "recipes" / "ds4" / "ANEDA-WEIGHTLESS-PICOM.md"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "aneda-defaults.json"
RECIPE_DIR = REPO_ROOT / "recipes" / "ds4"
LOSSLESS = RECIPE_DIR / "deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml"
OEA = RECIPE_DIR / "deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml"
PICOM = RECIPE_DIR / "deepseek-v4.1-flash-1017-picom-tp4-1m.yaml"
PICOM_DOCKERFILE = RECIPE_DIR / "Dockerfile.picom-ds41f"

HEADER = "| option | engine default | lossless shipped | OEA shipped | scope | why | source |"
COLUMNS = ("default", "lossless", "oea", "scope", "why", "source")
SCOPES = {"lane", "diagnostic", "test"}
BOOLEAN_FLAGS = {"--draft-head4", "--draft-markov8"}
AGGREGATES = {"ANEDA_ENGINE_ARGS", "ANEDA_FRONT_ARGS"}


def doc_tables(text: str) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Every seven-column row, keyed by option, and any duplicate/format problem."""
    rows: dict[str, dict[str, str]] = {}
    problems: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.strip() == HEADER:
            inside = True
            continue
        if not inside:
            continue
        if not line.startswith("|"):
            inside = False
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 7:
            problems.append(f"table row has {len(cells)} columns: {line[:80]}")
            continue
        if cells[0] == "option" or set(cells[0]) <= set("-"):
            continue
        name = cells[0]
        if name in rows:
            problems.append(f"{name}: documented twice")
            continue
        rows[name] = dict(zip(COLUMNS, cells[1:]))
    return rows, problems


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text.lower())


def _shipped(value: str) -> str:
    """The recipe-shaped form of a doc cell."""
    return "(empty)" if value == "" else value


def recipe_tokens(path: Path) -> list[tuple[str, str]]:
    """Every argv and env token a recipe ships, as (option, value)."""
    label = path.name
    text = path.read_text(encoding="utf-8")
    clean = _strip_comment_lines(text)
    env = _block(_section(clean, "env"))
    argv = _folded_env(clean, "ANEDA_ENGINE_ARGS", label)
    tokens: list[tuple[str, str]] = []
    words = argv.split()
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--setenv":
            if i + 1 >= len(words):
                raise ValueError(f"{label}: --setenv with no value")
            key, _, value = words[i + 1].partition("=")
            tokens.append((key, value))
            i += 2
        elif word in BOOLEAN_FLAGS:
            tokens.append((word, "1"))
            i += 1
        elif word.startswith("--"):
            if i + 1 >= len(words):
                raise ValueError(f"{label}: {word} with no value")
            tokens.append((word, words[i + 1]))
            i += 2
        else:
            raise ValueError(f"{label}: unexpected argv word {word}")
    for key, value in env.items():
        if key in AGGREGATES:
            continue
        tokens.append((key, value))
    for word in env.get("ANEDA_FRONT_ARGS", "").split():
        if word == "--prediction":
            tokens.append(("--prediction", "1"))
        elif word == "--steer-model-name":
            continue
        elif word.startswith("--steer-model-name="):
            tokens.append(("--steer-model-name", word.split("=", 1)[1]))
    front = env.get("ANEDA_FRONT_ARGS", "").split()
    for i, word in enumerate(front):
        if word == "--steer-model-name" and i + 1 < len(front):
            tokens.append(("--steer-model-name", front[i + 1]))
    return tokens


def _line(path: Path, number: int) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[number - 1] if 1 <= number <= len(lines) else ""


def _source_cites(source: str) -> list[tuple[str, str, int]]:
    """(label, recipe file, line) for `lossless file:N` and `OEA file:N`."""
    out = []
    for label in ("lossless", "OEA"):
        for match in re.finditer(rf"{label} ([A-Za-z0-9_.-]+\.yaml):(\d+)", source):
            out.append((label, match.group(1), int(match.group(2))))
    return out


def check_doc(text: str, fixture: dict) -> list[str]:
    rows, problems = doc_tables(text)
    fixture_names = {entry["name"] for entry in fixture["options"]}
    for entry in fixture["options"]:
        name = entry["name"]
        if name not in rows:
            problems.append(f"{name}: not documented")
        elif rows[name]["default"] != entry["default"]:
            problems.append(
                f"{name}: doc default {rows[name]['default']!r} != fixture {entry['default']!r}")
        elif rows[name]["scope"] not in SCOPES:
            problems.append(f"{name}: scope {rows[name]['scope']!r} is not lane/diagnostic/test")
    for name in rows:
        if name not in fixture_names:
            problems.append(f"{name}: documented but absent from the fixture")

    recipes = (("lossless", LOSSLESS, "lossless"), ("OEA", OEA, "oea"))
    for label, path, column in recipes:
        for name, value in recipe_tokens(path):
            if name not in rows:
                problems.append(f"{label}: {name}={value} is undocumented")
                continue
            documented = _shipped(rows[name][column])
            expected = _shipped(value)
            if documented == "—":
                problems.append(f"{label}: {name}={value} but the {column} cell is —")
            elif documented != expected:
                problems.append(
                    f"{label}: {name} doc {documented!r} != recipe {value!r}")

    # Every shipped cell that names a recipe line must be carried by that line.
    for name, row in rows.items():
        for label, recipe_name, number in _source_cites(row["source"]):
            recipe_path = RECIPE_DIR / recipe_name
            line = _line(recipe_path, number)
            cell = row["lossless" if label == "lossless" else "oea"]
            if cell in ("—", "see 6"):
                continue
            needle = '""' if cell == "(empty)" else cell
            if needle not in line:
                problems.append(
                    f"{name}: {label} cite {recipe_name}:{number} does not carry {cell!r}")

    # A `defaults:<line>` cite (the served name) must carry the shipped value too.
    for name, row in rows.items():
        for label, path, column in (("lossless", LOSSLESS, "lossless"), ("OEA", OEA, "oea")):
            match = re.search(rf"{label} defaults:(\d+)", row["source"])
            if not match:
                continue
            line = _line(path, int(match.group(1)))
            cell = row[column]
            if cell not in ("—", "see 6") and cell not in line:
                problems.append(
                    f"{name}: {label} defaults:{match.group(1)} does not carry {cell!r}")

    # The launcher-appended tokens are in the argv appendix.
    appendix = text.split("## 6. Shipped argv", 1)
    if len(appendix) != 2:
        problems.append("no shipped-argv appendix")
    else:
        body = appendix[1].split("## 7.", 1)[0]
        for token in ("--rank", "--mode", "--fleet", "--socket", "--disk-dir",
                      "--disk-tag", "--keep-gib", "DSGB10_OEA", "DSGB10_RING_DIRECT",
                      "DSGB10_CF_MLP"):
            if token not in body:
                problems.append(f"argv appendix does not document {token}")

    # Pins.
    for pin in ("ef5a3a3e2c8b0331a2893e5ce4bed2b385893d68",
                "sha256:ef7159183830c8d36114519026c9d90a215082a55bdfdc1fdf9450db624006fd",
                "1589ebaad349c28fa53ee02584ff0b48c1728522",
                "6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2",
                "8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633",
                "1bae0e1088993b9b82de08f59de5be5a34e42170",
                "b16335ab9c6de1ebc7da4a78cc72b4631a3624ce",
                "sha256:cecd0557547407fa56ecf695607bf6c51fcf6dc22b566067f6fc094783c17799",
                "ds41f-22a39ac", "2.2.0"):
        if pin not in text:
            problems.append(f"missing pin {pin}")

    # Picom patch names match the Picom Dockerfile.
    dockerfile = PICOM_DOCKERFILE.read_text(encoding="utf-8")
    for patch in ("picom-pr7-stream-tool-args.patch",
                  "picom-pr40-unit-interval.patch",
                  "picom-pr38-interleave.patch",
                  "picom-pr55-engram-prefault.patch",
                  "picom-pr58-weight-map.patch"):
        if patch not in dockerfile:
            problems.append(f"{patch} is not in {PICOM_DOCKERFILE.name}")
        if patch not in text:
            problems.append(f"doc does not name {patch}")
    if "ghcr.io/littlecedar/dgx-picom-ds41f" not in PICOM.read_text(encoding="utf-8"):
        problems.append("Picom recipe does not name its image")

    # No question marks, no private addresses or fleet hostnames.
    for number, line in enumerate(text.splitlines(), 1):
        if "?" in line:
            problems.append(f"line {number}: question mark")
        if ADDRESS.search(line) or HOST.search(line):
            problems.append(f"line {number}: private address or fleet hostname")
    return problems


def replace_cell(text: str, option: str, column: str, value: str) -> str:
    index = {"default": 2, "lossless": 3, "oea": 4}[column]
    for line in text.splitlines():
        if line.startswith(f"| {option} |"):
            cells = line.split("|")
            cells[index] = f" {value} "
            return text.replace(line, "|".join(cells), 1)
    raise ValueError(f"no row for {option}")


class AnedaDoc(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOC.read_text(encoding="utf-8")
        cls.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_doc_exists_and_has_tables(self):
        self.assertTrue(DOC.exists())
        rows, problems = doc_tables(self.text)
        self.assertEqual([], problems)
        self.assertGreater(len(rows), 200)
        self.assertEqual(len(rows), len(self.fixture["options"]))

    def test_doc_matches_fixture_recipes_and_pins(self):
        self.assertEqual([], check_doc(self.text, self.fixture))

    def test_fixture_engine_pin_matches_dockerfile_and_recipes(self):
        engine = self.fixture["engine"]
        dockerfile = (RECIPE_DIR / "Dockerfile.aneda-ds41f").read_text(encoding="utf-8")
        ref = re.search(r"^ARG ANEDA_REF=([0-9a-f]{40})$", dockerfile, re.MULTILINE)
        self.assertIsNotNone(ref)
        self.assertEqual(engine["ref"], ref.group(1))
        self.assertEqual(engine["version"],
                         (RECIPE_DIR / "aneda.version").read_text(encoding="utf-8").strip())
        for path in (LOSSLESS, OEA, RECIPE_DIR / "deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml",
                     RECIPE_DIR / "deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml"):
            with self.subTest(recipe=path.name):
                self.assertIn(engine["image"], path.read_text(encoding="utf-8"))

    def test_recipe_token_parser_acted_on_real_content(self):
        for path in (LOSSLESS, OEA):
            tokens = recipe_tokens(path)
            self.assertGreater(len(tokens), 20, path.name)
            names = {name for name, _ in tokens}
            self.assertIn("--max-ctx", names)
            self.assertIn("DSGB10_BUDGET", names)
            self.assertIn("WEIGHTLESS_STEER_PATH", names)


class NegativeControls(unittest.TestCase):
    """A wrong shipped value and a wrong default must both be reported."""

    @classmethod
    def setUpClass(cls):
        cls.text = DOC.read_text(encoding="utf-8")
        cls.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_wrong_shipped_value_is_caught(self):
        bad = replace_cell(self.text, "DSGB10_BUDGET", "lossless", "9")
        problems = check_doc(bad, self.fixture)
        self.assertTrue(any("DSGB10_BUDGET" in problem for problem in problems), problems)

    def test_wrong_default_is_caught(self):
        bad = replace_cell(self.text, "--slots", "default", "8")
        problems = check_doc(bad, self.fixture)
        self.assertTrue(any("--slots" in problem for problem in problems), problems)

    def test_wrong_scope_is_caught(self):
        bad = replace_cell(self.text, "--slots", "default", "1")
        bad = bad.replace("| --slots | 1 | 16 | 16 | lane |", "| --slots | 1 | 16 | 16 | nope |")
        problems = check_doc(bad, self.fixture)
        self.assertTrue(any("--slots" in problem for problem in problems), problems)

    def test_a_question_mark_is_caught(self):
        bad = self.text + "\nIs this a question?\n"
        problems = check_doc(bad, self.fixture)
        self.assertTrue(any("question mark" in problem for problem in problems), problems)

    def test_a_private_address_is_caught(self):
        bad = self.text + "\nSee " + "10.0.4." + "31 for the node.\n"
        problems = check_doc(bad, self.fixture)
        self.assertTrue(any("private address" in problem for problem in problems), problems)


if __name__ == "__main__":
    unittest.main()
