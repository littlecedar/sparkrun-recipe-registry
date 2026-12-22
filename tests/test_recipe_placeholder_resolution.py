"""Guard: every {placeholder} in a shipped recipe's command must resolve.

Run:
    python3 -m unittest discover -s tests -v

Stdlib-only, deliberate. Recipes are parsed as text with the hand-rolled
subset parser (no PyYAML), per AGENTS.md.

Why this exists. 2026-10-11: an edit to
`recipes/ornith/ornith-1.5-35b-a3b-nvfp4-dflash2-sglang.yaml` accidentally
cut the adjacent `speculative_algorithm: DFLASH` default while removing a
comment. `sparkrun recipe validate` PASSED — it does not check that a
`{placeholder}` in `command:` has a corresponding default — and the recipe
pushed, so the next boot died at the engine with
`Unknown speculative algorithm name: {SPECULATIVE_ALGORITHM}`: the
unresolved literal flowed into the serve line verbatim. This guard closes
that gap: every placeholder in every shipped recipe's `command:` must come
from the recipe's `defaults`, a known top-level field, or the runtime's
injected set.

Negative controls live in NegativeControls: a command referencing a missing
default must FAIL, and comments must be stripped before matching so prose
that quotes a placeholder does not fire the guard.

Known blind spots (documented, not enforced): a `{placeholder}` nested inside a `defaults:` VALUE
that is consumed wholesale (e.g. a JSON blob under `speculative_config`) is not checked, and
PLACEHOLDER_RE is snake_case-only. No shipped recipe trips either today. The LiteralShaConsistency
class below additionally guards the literal snapshot-path pattern: in a recipe that hardcodes
`/cache/.../snapshots/<sha>` and/or `--revision=<sha>`, every 40-hex token in the command must equal
the top-level `model_revision`, so a revision bump cannot silently serve a stale snapshot.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RECIPES_DIR = REPO_ROOT / "recipes"

# Placeholders sparkrun itself injects or that are documented escape hatches,
# not `defaults:` keys.
INJECTED = {
    "model",       # sparkrun rewrites to the prepared snapshot path
    "model_revision",  # sparkrun renders from the top-level pin / manifest
    "extra_args",  # documented escape hatch (qwen3 lane), appended last
}

PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_]+)\}")


def strip_comment_lines(text: str) -> str:
    """Drop whole-line `#` comments so prose quoting a placeholder is inert."""
    return "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )



def _defaults_keys(text: str) -> set[str]:
    """Top-level keys under the `defaults:` block, indentation-2 flat keys.

    The recipes use a flat `defaults:` mapping (no nesting), so any line
    matching `^  ([a-z0-9_]+):` inside the block is a key. The block ends at
    the next top-level key (`command:`, `env:`, ...).
    """
    keys: set[str] = set()
    in_defaults = False
    for ln in text.splitlines():
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if re.match(r"^[a-z0-9_]+:", ln):
            in_defaults = ln.startswith("defaults:")
            continue
        if in_defaults:
            m = re.match(r"^  ([a-z0-9_]+):", ln)
            if m:
                keys.add(m.group(1))
    return keys


class PlaceholderResolution(unittest.TestCase):
    def test_every_placeholder_resolves_in_every_recipe(self):
        checked = 0
        for path in sorted(RECIPES_DIR.glob("*/*.yaml")):
            text = strip_comment_lines(path.read_text(encoding="utf-8"))
            command_match = re.search(r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)", text, re.M | re.S)
            if command_match is None:
                # Plugin runtimes generate the command; there are no placeholders here.
                continue
            command = command_match.group(1) or ""
            defaults = _defaults_keys(text)
            missing = sorted(
                {
                    tok
                    for tok in PLACEHOLDER_RE.findall(command)
                    if tok not in defaults and tok not in INJECTED
                }
            )
            self.assertEqual(
                missing,
                [],
                f"{path.relative_to(REPO_ROOT)}: command placeholders with no "
                f"defaults entry (boot would inject the literal): {missing}",
            )
            checked += 1
        self.assertGreater(checked, 15, "expected to check the full shipped set")


def _description_errors(text: str) -> list[str]:
    """`description:` must sit at column 0; nesting it under `metadata:` is the
    pre-0.4 form (sparkrun reads the top-level key and folds it into metadata on
    export, so a nested block still parses and silently reverts the migration).
    """
    errors = []
    if not re.search(r"(?m)^description:\s*\S", text):
        errors.append("no top-level `description:`")
    if re.search(r"(?m)^  description:", text):
        errors.append("`description:` is nested under `metadata:`")
    return errors


class DescriptionPlacement(unittest.TestCase):
    def test_every_recipe_has_a_top_level_description(self):
        checked = 0
        for path in sorted(RECIPES_DIR.glob("*/*.yaml")):
            text = strip_comment_lines(path.read_text(encoding="utf-8"))
            self.assertEqual(
                _description_errors(text),
                [],
                f"{path.relative_to(REPO_ROOT)}: {_description_errors(text)}",
            )
            checked += 1
        self.assertGreater(checked, 40, "expected the full shipped set")


class NegativeControls(unittest.TestCase):
    def test_missing_default_fails(self):
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "defaults:\n"
            "  port: 8000\n"
            "command: >\n"
            "  serve --flag {not_a_default}\n"
        )
        command = re.search(r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)", text, re.M | re.S)
        defaults = _defaults_keys(text)
        missing = [
            tok
            for tok in PLACEHOLDER_RE.findall(command.group(1))
            if tok not in defaults and tok not in INJECTED
        ]
        self.assertEqual(missing, ["not_a_default"])

    def test_commented_placeholder_is_ignored(self):
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "defaults:\n"
            "  port: 8000\n"
            "# the {ghost} placeholder is quoted in this comment only\n"
            "command: >\n"
            "  serve --port {port}\n"
        )
        stripped = strip_comment_lines(text)
        command = re.search(r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)", stripped, re.M | re.S)
        defaults = _defaults_keys(stripped)
        missing = [
            tok
            for tok in PLACEHOLDER_RE.findall(command.group(1))
            if tok not in defaults and tok not in INJECTED
        ]
        self.assertEqual(missing, [])

    def test_nested_description_fails(self):
        text = (
            "recipe_version: 2\n"
            "metadata:\n"
            "  description: x\n"
            "  maintainer: y\n"
        )
        self.assertEqual(_description_errors(text),
                         ["no top-level `description:`",
                          "`description:` is nested under `metadata:`"])


class LiteralShaConsistency(unittest.TestCase):
    """In a recipe that hardcodes the snapshot-path pattern, every 40-hex token
    in the command must equal the top-level `model_revision` — otherwise a
    revision bump that edits one of the three places (top-level pin, snapshot
    path, --revision=) silently serves a stale snapshot or dies at
    distribution.

    Exemption (2026-10-26): 40-hex tokens inside a `--speculative-config`
    literal name a DIFFERENT model — the drafter, staged by pool snapshot
    because SpeculativeConfig cannot resolve a repo id under HF_HUB_OFFLINE
    (attic/explore/zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm.yaml, commit 3de5d70).
    The drafter has no top-level pin to check against; the target model's own
    snapshot tokens stay pinned by the rule.

    Exemption (2026-10-26, mirrors 7fa352d): 40-hex tokens inside an
    `-md <path>` literal name the llama.cpp draft head — the same
    different-artifact class (the head can live at its own revision inside
    the same model repo and has no top-level pin of its own;
    recipes/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp.yaml
    names the Q8_0 head's snapshot path, which since the 2026-11-07 family
    move is the same revision the main GGUF pins). The main model's
    snapshot tokens stay pinned.
    """

    SHA_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")

    @classmethod
    def _command_shas(cls, command_text: str) -> set[str]:
        exempt_spans = []
        spec = re.search(r"--speculative-config\s*'[^']*'", command_text)
        if spec:
            exempt_spans.append(spec.span())
        # llama.cpp's draft-model flag: the head is its own artifact at its
        # own revision (the MTP-head class, mirrors the drafter exemption).
        for md in re.finditer(r"-md\s+\S+", command_text):
            exempt_spans.append(md.span())
        return {
            m.group(0)
            for m in cls.SHA_RE.finditer(command_text)
            if not any(s <= m.start() < e for s, e in exempt_spans)
        }

    def test_command_shas_match_model_revision(self):
        checked = 0
        for path in sorted(RECIPES_DIR.glob("*/*.yaml")):
            text = strip_comment_lines(path.read_text(encoding="utf-8"))
            pin = re.search(r"^model_revision:\s*([0-9a-f]{40})\s*$", text, re.M)
            if not pin:
                continue
            command = re.search(
                r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)", text, re.M | re.S
            )
            if command is None:
                # Plugin runtimes generate the command; no literal command SHAs exist.
                continue
            shas = self._command_shas(command.group(1) or "")
            unexpected = sorted(s for s in shas if s != pin.group(1))
            self.assertEqual(
                unexpected,
                [],
                f"{path.relative_to(REPO_ROOT)}: command carries a 40-hex token "
                f"that does not match model_revision {pin.group(1)}: {unexpected}",
            )
            checked += 1
        self.assertGreaterEqual(checked, 3, "expected the literal-path recipes")

    def test_mismatched_revision_fails(self):
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "model_revision: " + "a" * 40 + "\n"
            "command: >\n"
            "  vllm serve\n"
            "  /cache/huggingface/hub/models--m--n/snapshots/" + "b" * 40 + "\n"
            "  --revision=" + "c" * 40 + "\n"
        )
        command = re.search(
            r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)",
            strip_comment_lines(text), re.M | re.S,
        )
        shas = self._command_shas(command.group(1))
        self.assertEqual(len(shas), 2, "control must produce two distinct SHAs")

    def test_drafter_snapshot_token_is_exempt(self):
        # The Beam shape: the target snapshot matches the pin; the DFlash2
        # drafter rides its own pool snapshot inside --speculative-config.
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "model_revision: " + "a" * 40 + "\n"
            "command: >\n"
            "  vllm serve /cache/huggingface/hub/models--m--n/snapshots/" + "a" * 40 + "\n"
            "  --revision=" + "a" * 40 + "\n"
            "  --speculative-config '{\"model\":\"/cache/huggingface/hub/"
            "models--m--draft/snapshots/" + "d" * 40 + "\",\"n\":7}'\n"
        )
        command = re.search(
            r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)",
            strip_comment_lines(text), re.M | re.S,
        )
        self.assertEqual(self._command_shas(command.group(1)), {"a" * 40})

    def test_drafter_config_does_not_shield_target_mismatch(self):
        # The exemption must not let a stale TARGET snapshot hide behind a
        # drafter line that also happens to carry a mismatched sha.
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "model_revision: " + "a" * 40 + "\n"
            "command: >\n"
            "  vllm serve /cache/huggingface/hub/models--m--n/snapshots/" + "b" * 40 + "\n"
            "  --speculative-config '{\"model\":\"/cache/huggingface/hub/"
            "models--m--draft/snapshots/" + "d" * 40 + "\"}'\n"
        )
        command = re.search(
            r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)",
            strip_comment_lines(text), re.M | re.S,
        )
        self.assertEqual(self._command_shas(command.group(1)), {"b" * 40})

    def test_mtp_head_token_is_exempt(self):
        # The Mellum shape: the main GGUF snapshot matches the pin; the Q8_0
        # MTP head rides its own pool snapshot inside the -md path.
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "model_revision: " + "a" * 40 + "\n"
            "command: >\n"
            "  llama-server -m /cache/huggingface/hub/models--m--n/snapshots/" + "a" * 40 + "\n"
            "  -md /cache/huggingface/hub/models--m--n/snapshots/" + "d" * 40 + "/mtp/head.gguf\n"
        )
        command = re.search(
            r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)",
            strip_comment_lines(text), re.M | re.S,
        )
        self.assertEqual(self._command_shas(command.group(1)), {"a" * 40})

    def test_mtp_head_does_not_shield_target_mismatch(self):
        # Negative control: a stale TARGET snapshot must still fail even when
        # the -md line also carries a foreign sha.
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "model_revision: " + "a" * 40 + "\n"
            "command: >\n"
            "  llama-server -m /cache/huggingface/hub/models--m--n/snapshots/" + "b" * 40 + "\n"
            "  -md /cache/huggingface/hub/models--m--n/snapshots/" + "d" * 40 + "/mtp/head.gguf\n"
        )
        command = re.search(
            r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)",
            strip_comment_lines(text), re.M | re.S,
        )
        self.assertEqual(self._command_shas(command.group(1)), {"b" * 40})


class InertDefaults(unittest.TestCase):
    """A `defaults:` key the `command:` never references never reaches the
    engine — sparkrun's render only substitutes placeholders, so such a key is
    a silent drop (`-o key=` cannot reach it either). The session that found
    this shipped three: `moe_backend`, `tensor_parallel` and
    `num_speculative_tokens` all looked wired and were not, and one of them
    (`moe_backend`) was only caught by a subagent boot.
    Exceptions, with reasons: `tensor_parallel` is read by placement and
    scheduling (`BASE_CONSUMED_CONFIG_KEYS`, not engine wiring), so a template
    that spells no `--tp` flag still consumes it; `extra_args` is a documented
    escape hatch whose wiring is per-recipe (two qwen4 arm recipes predate this
    guard and do not reference it); `mm_encoder_tp_mode` is read by the vLLM
    runtime's flag map for the ornith 397B arm rather than by its template; and
    `speculative_draft_model_revision` is read by the sglang runtime's draft
    *distribution* path (`runtimes/sglang.py::_detect_speculative_draft_revision`)
    rather than by a serve flag, so an arm may declare it purely to pin the
    snapshot sparkrun stages on a node; and `max_num_seqs` is read by the
    benchmark meta parser (`autofactory/executor.py::parse_recipe_meta`) as the
    perf slot cap (`pipeline/perf.py`), while the engine's own grant is spelled
    in the recipe's env, so a custom launcher that renders slots itself declares
    the cap without a command placeholder.
    """

    ALLOWED_UNREFERENCED = {
        "extra_args",
        "max_num_seqs",
        "mm_encoder_tp_mode",
        "speculative_draft_model_revision",
        "tensor_parallel",
    }
    # host/port are conventionally referenced too, but a couple of recipes pass
    # them via other spellings; do not police them here.
    NOT_POLICED = {"host", "port"}

    def _blocks(self, text: str):
        defaults = re.search(r"^defaults:\n((?:  .*\n|\n)*)", text, re.M)
        command = re.search(r"^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)", text, re.M | re.S)
        return defaults, command

    def test_every_default_reaches_the_command(self):
        checked = 0
        for path in sorted(RECIPES_DIR.glob("*/*.yaml")):
            text = strip_comment_lines(path.read_text(encoding="utf-8"))
            defaults, command = self._blocks(text)
            if not defaults or not command:
                continue
            keys = set(re.findall(r"^  ([a-z0-9_]+):", defaults.group(1), re.M))
            refs = set(PLACEHOLDER_RE.findall(command.group(1) or ""))
            inert = sorted(keys - refs - self.ALLOWED_UNREFERENCED - self.NOT_POLICED)
            self.assertEqual(
                inert, [],
                f"{path.relative_to(REPO_ROOT)}: defaults the command never "
                f"references (silent drop, -o cannot reach them): {inert}",
            )
            checked += 1
        self.assertGreater(checked, 15, "expected the full shipped set")

    def test_inert_default_fails(self):
        text = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "defaults:\n"
            "  port: 8000\n"
            "  moe_backend: marlin\n"
            "command: >\n"
            "  serve --port {port}\n"
        )
        defaults, command = self._blocks(text)
        keys = set(re.findall(r"^  ([a-z0-9_]+):", defaults.group(1), re.M))
        refs = set(PLACEHOLDER_RE.findall(command.group(1) or ""))
        inert = sorted(keys - refs - self.ALLOWED_UNREFERENCED - self.NOT_POLICED)
        self.assertEqual(inert, ["moe_backend"])

    def test_flag_map_keys_are_inert_in_a_template_recipe(self):
        """A runtime flag map feeds only the command-LESS path.

        llama.cpp's map is consumed in `runtimes/llama_cpp.py::_build_command`;
        with a `command:` template, `generate_command` returns the render after
        only `-hf`→`-m`, `--split-mode`, `--alias`, skip-strip and `--mmproj`
        handling (read 2026-10-17), so `jinja:`/`webui:`/`mmap:` defaults are
        silent drops exactly as in any other lane — the registry's first
        llama-cpp arm carried them until the boot path was traced.
        """
        llama = (
            "recipe_version: 2\n"
            "model: m/n\n"
            "runtime: llama-cpp\n"
            "defaults:\n"
            "  port: 8000\n"
            "  jinja: true\n"
            "  webui: false\n"
            "command: >\n"
            "  llama-server -hf {model} --port {port} --jinja --no-webui\n"
        )
        defaults, command = self._blocks(llama)
        keys = set(re.findall(r"^  ([a-z0-9_]+):", defaults.group(1), re.M))
        refs = set(PLACEHOLDER_RE.findall(command.group(1) or ""))
        inert = sorted(keys - refs - self.ALLOWED_UNREFERENCED - self.NOT_POLICED)
        self.assertEqual(inert, ["jinja", "webui"],
                         "a flag-map key the template never references is a silent drop")


class ServedModelNameNotRebound(unittest.TestCase):
    """`--served-model-name {model}` serves the prepared snapshot path on a launch.

    sparkrun rebinds every `{model}` occurrence to the prepared on-disk snapshot path
    (`models/runtime.py::bind_runtime_models`), so the engine advertises
    `/cache/huggingface/hub/models--<org>--<name>/snapshots/<sha>` as its model id, while `-n`
    still prints the repo id (bindings exist only on a launch). A `command:`-templated sglang
    recipe with no flag at all is the same defect with the flag omitted: SGLang falls back to
    the `--model-path` value. The supported spelling declares the literal and renders the flag
    from it — `defaults.served_model_name: <repo id>` plus
    `--served-model-name {served_model_name}` (sparkrun's own suggestion,
    `core/validation.py:339-343`).

    Exceptions, with reasons: the three ds4 shim arms render `{model}` on purpose — an
    in-container launcher normalizes the path back to the repo id before the engine starts
    (`recipes/ds4/mods/tensorfold-dsv41-launcher/launcher.py:176-196`,
    `recipes/ds4/mods/dsv41-sglang-overlay/launcher.py:391-395`), guarded by tests/test_ds4_recipes.py.
    """

    # A recipe that mounts either of these launchers rewrites a rendered
    # `--served-model-name` path back to the repo id before the engine starts
    # (`mods/dsv41-sglang-overlay/launcher.py::_clean_served_name`,
    # (`recipes/ds4/mods/tensorfold-dsv41-launcher/launcher.py::served_model_name`), so the
    # `{model}` spelling is correct there. Derived, not listed: a hand-maintained
    # allowlist goes stale the moment a new arm lands (three red mains on
    # 2026-11-10, the last two from the marlin serial/dummy probes).
    NORMALISING_MODS = ("dsv41-sglang-overlay", "tensorfold-dsv41-launcher")

    def _normalises_served_name(self, text: str) -> bool:
        body = strip_comment_lines(text)
        return any(mod in body for mod in self.NORMALISING_MODS)

    REBOUND = re.compile(r"--served-model-name\s+\{model\}")

    def _rebound(self, text: str) -> bool:
        return bool(self.REBOUND.search(strip_comment_lines(text)))


    def test_no_recipe_renders_the_flag_from_model(self):
        offenders = []
        checked = 0
        for path in sorted(RECIPES_DIR.glob("*/*.yaml")):
            rel = path.relative_to(RECIPES_DIR).as_posix()
            checked += 1
            text = path.read_text(encoding="utf-8")
            if self._normalises_served_name(text):
                continue
            if self._rebound(text):
                offenders.append(rel)
        self.assertEqual(
            offenders, [],
            f"recipes rendering --served-model-name from {{model}} (a launch serves the "
            f"prepared snapshot path as the model id): {offenders}",
        )
        self.assertGreater(checked, 15, "expected the full shipped set")

    def test_every_sglang_command_recipe_declares_a_served_name(self):
        missing = []
        for path in sorted(RECIPES_DIR.glob("*/*.yaml")):
            rel = path.relative_to(RECIPES_DIR).as_posix()
            raw = path.read_text(encoding="utf-8")
            if self._normalises_served_name(raw):
                continue
            text = strip_comment_lines(raw)
            is_sglang = bool(re.search(r"^runtime: sglang", text, re.M)) or (
                not re.search(r"^runtime:", text, re.M) and "sglang serve" in text
            )
            if not is_sglang or not re.search(r"^command: *>", text, re.M):
                continue  # command-less recipes auto-inject recipe.model
            if not re.search(r"^  served_model_name:", text, re.M):
                missing.append(rel)
        self.assertEqual(
            missing, [],
            f"sglang command recipes with no declared served_model_name (the engine then "
            f"advertises the --model-path value): {missing}",
        )

    def test_negative_controls(self):
        # the pre-fix spelling fires; the declared spelling does not.
        self.assertTrue(self._rebound("  --served-model-name {model}\n"))
        self.assertFalse(self._rebound("  --served-model-name {served_model_name}\n"))
        # prose quoting the old spelling in a comment must stay inert.
        self.assertFalse(self._rebound("  # was: --served-model-name {model}\n"))
        # the exemption is the mount, not the flag spelling.
        self.assertFalse(self._normalises_served_name("  --served-model-name {model}\n"))
        self.assertTrue(
            self._normalises_served_name('mods:\n- "mods/dsv41-sglang-overlay"\n')
        )
        self.assertFalse(
            self._normalises_served_name("# mods/dsv41-sglang-overlay\n"
                                         "  --served-model-name {model}\n")
        )


if __name__ == "__main__":
    unittest.main()

