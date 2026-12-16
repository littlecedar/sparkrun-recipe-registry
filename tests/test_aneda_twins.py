"""The Aneda twins stay in sync except where the allowlist says they may differ.

`deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml` (lossless) and its `-oea` twin are
one arm behind two switches. Only the arm selector, the front's `--prediction`
and the `DSGB10_*` ratchet levers may differ; a retune that lands on one file
and not the other is a measured delta with no lever behind it.

Run:
    uv run python -B -m unittest tests.test_aneda_twins -v
"""

from __future__ import annotations

import itertools
import re
import tempfile
import unittest
from pathlib import Path

from tests.test_ds4_recipes import Recipe, _block, _section, _strip_comment_lines

REPO_ROOT = Path(__file__).resolve().parent.parent
RECIPE_DIR = REPO_ROOT / "recipes" / "ds4"
LOSSLESS = RECIPE_DIR / "deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml"
OEA = RECIPE_DIR / "deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml"
LOSSLESS_1214 = RECIPE_DIR / "deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml"
OEA_1214 = RECIPE_DIR / "deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml"
TWIN_PAIRS = ((LOSSLESS, OEA), (LOSSLESS_1214, OEA_1214))

# env keys the pair may disagree on. ANEDA_ENGINE_ARGS is compared token-wise.
ENV_ALLOWED = {"ANEDA_OEA", "ANEDA_FRONT_ARGS", "ANEDA_ENGINE_ARGS"}
# Inside ANEDA_ENGINE_ARGS only these setenv keys may differ (the ratchet levers
# are measured on the lossless arm and interact with OEA).
ENGINE_ARGS_ALLOWED = "--setenv DSGB10_"
# Sections compared as text; `description:` and `metadata:` prose may differ.
SECTIONS = ("mods", "executor_config", "distribution_config", "readiness")
STRUCTURED = {"description", "metadata", "env", "defaults", "command", *SECTIONS}
REQUIRED_ENV = (
    "ANEDA_ENGINE_ARGS", "ANEDA_OEA", "ANEDA_FRONT_ARGS", "ANEDA_AUTH",
    "ANEDA_VISION", "ANEDA_MAX_TOKENS", "WEIGHTLESS_STEER_PATH",
    "WEIGHTLESS_STEER_ALPHA", "WEIGHTLESS_STEER_LAYERS", "WEIGHTLESS_STEER_MODEL",
)
REQUIRED_DEFAULTS = ("port", "served_model_name")
REQUIRED_TOP = ("model", "model_revision", "runtime", "container", "min_nodes")


def _folded_env(clean: str, key: str, label: str) -> str:
    """One `key: >-` folded env value, joined the way the engine sees its argv."""
    lines = _section(clean, "env")
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s+)%s:\s*[>|]-?\s*$" % re.escape(key), ln)
        if not m:
            continue
        indent = len(m.group(1))
        parts = []
        for nxt in lines[i + 1:]:
            if not nxt.strip():
                continue
            if len(nxt) - len(nxt.lstrip()) <= indent:
                break
            parts.append(nxt.strip())
        if not parts:
            raise ValueError(f"{label}: {key} parsed empty")
        return " ".join(parts)
    raise ValueError(f"{label}: no folded {key} in env")


def _engine_tokens(value: str, label: str) -> list[str]:
    """The engine argv as logical tokens, ratchet levers dropped.

    `--setenv K=V` is one token, so removing a lever does not leave a dangling
    `--setenv` behind and fake a drift. Everything else -- `--max-ctx`,
    `--slots`, `--big-slots`, a future `--small-ctx` -- stays and is compared.
    """
    toks = value.split()
    out: list[str] = []
    i = 0
    while i < len(toks):
        if toks[i] == "--setenv":
            if i + 1 >= len(toks):
                raise ValueError(f"{label}: --setenv with no key")
            out.append("--setenv " + toks[i + 1])
            i += 2
        else:
            out.append(toks[i])
            i += 1
    if not out:
        raise ValueError(f"{label}: engine argv parsed empty")
    return [t for t in out if not t.startswith(ENGINE_ARGS_ALLOWED)]


def _section_text(clean: str, key: str, label: str) -> str:
    text = "\n".join(" ".join(ln.split()) for ln in _section(clean, key) if ln.strip())
    if not text:
        raise ValueError(f"{label}: {key} section parsed empty")
    return text


def _top_scalars(clean: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in clean.splitlines():
        m = re.match(r"^([a-z_]+):[ \t]+(\S.*)$", ln)
        if m and m.group(1) not in STRUCTURED:
            out[m.group(1)] = m.group(2).strip()
    return out


def _compare(label_a: str, label_b: str, a: dict[str, str], b: dict[str, str],
             prefix: str) -> list[str]:
    drift: list[str] = []
    for key in sorted(set(a) | set(b)):
        if key not in a or key not in b:
            who = label_a if key in a else label_b
            drift.append(f"{prefix}{key}: present only in {who}")
        elif a[key] != b[key]:
            drift.append(f"{prefix}{key}: {a[key]!r} != {b[key]!r}")
    return drift


def twin_drift(lossless_text: str, oea_text: str,
               names: tuple[str, str] = ("lossless", "oea")) -> list[str]:
    """Every guarded difference between the twins; empty when they are in sync.

    Takes file contents, not paths, so a control can mutate a copy in a temp
    directory. Raises ValueError on an empty or incomplete parse rather than
    passing vacuously.
    """
    if not lossless_text.strip() or not oea_text.strip():
        raise ValueError("empty recipe text")
    label_a, label_b = names
    parsed = []
    for text, label in ((lossless_text, label_a), (oea_text, label_b)):
        r = Recipe(text, label)
        clean = _strip_comment_lines(text)
        if not r.command_template:
            raise ValueError(f"{label}: no command: block")
        env = _block(_section(clean, "env"))
        env["ANEDA_ENGINE_ARGS"] = _folded_env(clean, "ANEDA_ENGINE_ARGS", label)
        for key in REQUIRED_ENV:
            if key not in env:
                raise ValueError(f"{label}: env key {key} missing")
        for key in REQUIRED_DEFAULTS:
            if key not in r.defaults:
                raise ValueError(f"{label}: defaults key {key} missing")
        parsed.append((r, env, clean))
    (a, a_env, a_clean), (b, b_env, b_clean) = parsed

    drift: list[str] = []
    drift += _compare(label_a, label_b,
                      {k: v for k, v in a_env.items() if k not in ENV_ALLOWED},
                      {k: v for k, v in b_env.items() if k not in ENV_ALLOWED},
                      "env.")
    a_tok = _engine_tokens(a_env["ANEDA_ENGINE_ARGS"], label_a)
    b_tok = _engine_tokens(b_env["ANEDA_ENGINE_ARGS"], label_b)
    for i, (x, y) in enumerate(itertools.zip_longest(a_tok, b_tok)):
        if x != y:
            flag = next((t for t in reversed(a_tok[:i + 1]) if t.startswith("--")), "argv")
            drift.append(f"env.ANEDA_ENGINE_ARGS {flag}: {x!r} != {y!r}")
            break
    drift += _compare(label_a, label_b, a.defaults, b.defaults, "defaults.")
    if a.command_template != b.command_template:
        drift.append(f"command: {a.command_template!r} != {b.command_template!r}")
    for key in SECTIONS:
        sa = _section_text(a_clean, key, label_a)
        sb = _section_text(b_clean, key, label_b)
        if sa != sb:
            drift.append(f"{key}: differs")
    a_top, b_top = _top_scalars(a_clean), _top_scalars(b_clean)
    for key in REQUIRED_TOP:
        if key not in a_top or key not in b_top:
            raise ValueError(f"top-level {key} missing")
    drift += _compare(label_a, label_b, a_top, b_top, "")
    # A block key that exists on one side only (a new section, a dropped one) is
    # drift too; `description:`/`metadata:` prose may differ and is exempt.
    for label, clean, other in ((label_a, a_clean, b_clean), (label_b, b_clean, a_clean)):
        mine = set(re.findall(r"(?m)^([a-z_]+):", clean)) - {"description", "metadata"}
        theirs = set(re.findall(r"(?m)^([a-z_]+):", other)) - {"description", "metadata"}
        for key in sorted(mine - theirs):
            drift.append(f"top-level {key}: present only in {label}")
    for key in sorted(set(a.metadata) ^ set(b.metadata)):
        who = label_a if key in a.metadata else label_b
        drift.append(f"metadata.{key}: present only in {who}")
    return drift


class AnedaTwins(unittest.TestCase):
    def test_names_pin_the_pair(self):
        """A rename must break this guard, not silently drop the comparison."""
        self.assertEqual(LOSSLESS.name, "deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml")
        self.assertEqual(OEA.name, "deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml")
        self.assertEqual(LOSSLESS_1214.name, "deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml")
        self.assertEqual(OEA_1214.name, "deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml")
        for lossless, oea in TWIN_PAIRS:
            self.assertTrue(lossless.name.endswith("-tp4-1m.yaml"))
            self.assertTrue(oea.name.endswith("-tp4-1m-oea.yaml"))

    def test_the_twins_are_in_sync(self):
        for lossless, oea in TWIN_PAIRS:
            with self.subTest(pair=lossless.name):
                self.assertEqual([], twin_drift(lossless.read_text(), oea.read_text()))

    def test_1214_twins_pin_the_1214_vector_and_encoding(self):
        for path in (LOSSLESS_1214, OEA_1214):
            r = Recipe(path.read_text(), path.name)
            with self.subTest(recipe=path.name):
                self.assertEqual(r.env["ANEDA_ENCODING"], "1214")
                self.assertEqual(r.env["WEIGHTLESS_STEER_ALPHA"], "1.0")
                self.assertEqual(r.env["WEIGHTLESS_STEER_LAYERS"], "1-30")
                self.assertEqual(
                    r.env["GLP_REPO"], "msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40")
                self.assertEqual(
                    r.env["GLP_REVISION"], "6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2")
                self.assertEqual(
                    r.env["GLP_FILE"], "glp.dsv41-flash-1214-GLP-40-L1-30.gguf")
                self.assertEqual(
                    r.env["GLP_SHA256"],
                    "8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633")

    def test_an_empty_parse_raises(self):
        with self.assertRaises(ValueError):
            twin_drift("", "")
        with self.assertRaises(ValueError):
            twin_drift(LOSSLESS.read_text(), "")


class AnedaTwinsNegativeControls(unittest.TestCase):
    """Mutation controls: each must report the drift and name the key."""

    def _mutated_drift(self, old: str, new: str) -> list[str]:
        """Mutate a copy of one twin in a temp dir, never the real tree."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / LOSSLESS.name).write_text(LOSSLESS.read_text(), encoding="utf-8")
            twin = root / OEA.name
            text = OEA.read_text()
            self.assertIn(old, text, f"control anchor {old!r} vanished")
            twin.write_text(text.replace(old, new, 1), encoding="utf-8")
            return twin_drift((root / LOSSLESS.name).read_text(encoding="utf-8"),
                              twin.read_text(encoding="utf-8"))

    def test_control_a_different_slot_count_is_caught(self):
        drift = self._mutated_drift("--slots 16", "--slots 8")
        self.assertTrue(drift, "a slot-count change passed the twin guard")
        self.assertIn("ANEDA_ENGINE_ARGS", drift[0])
        self.assertIn("--slots", drift[0])

    def test_control_a_different_reply_ceiling_is_caught(self):
        drift = self._mutated_drift('ANEDA_MAX_TOKENS: "262144"',
                                    'ANEDA_MAX_TOKENS: "131072"')
        self.assertTrue(drift, "a reply-ceiling change passed the twin guard")
        self.assertIn("ANEDA_MAX_TOKENS", drift[0])

    def test_control_a_ratchet_lever_is_allowed_to_differ(self):
        drift = self._mutated_drift(" --setenv DSGB10_CERT=1", "")
        self.assertEqual([], drift, "a DSGB10_ lever was not allowed to differ")

    def test_control_1214_twin_reply_ceiling_is_caught(self):
        text = OEA_1214.read_text()
        mutated = text.replace('ANEDA_MAX_TOKENS: "262144"', 'ANEDA_MAX_TOKENS: "131072"', 1)
        self.assertNotEqual(text, mutated)
        drift = twin_drift(LOSSLESS_1214.read_text(), mutated)
        self.assertTrue(drift, "a 1214 twin drift passed the guard")
        self.assertIn("ANEDA_MAX_TOKENS", drift[0])


if __name__ == "__main__":
    unittest.main()
