"""The TTR A/B rig needs four arms to carry an `{extra_args}` slot.

Why: `-o extra_args=…` is the only override channel that reaches an engine flag,
and a recipe without the slot swallows it silently (recipes/ds4/README.md:1356).
The empty-value case must be inert: rendering the shipped default and rendering
the command with the slot line deleted must produce the same argv.  No sparkrun
import here (CI installs it late), so the fold is reproduced from the YAML's own
block-scalar rules: `>` folds newlines to spaces, so a blank/whitespace-only line
contributes nothing once shlex tokenizes.
"""

from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ARMS = (
    "recipes/qwen4/qwen4-35b-a3b-nvfp4-solo-vllm.yaml",
    "recipes/qwen4/qwen4-35b-a3b-mxfp4-fp8attn-solo-vllm.yaml",
    "recipes/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml",
    "recipes/media/wemm-video-35b-a3b-nvfp4-av-vllm.yaml",
)


def _command_block(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.rstrip() == "command: >":
            block = []
            for body in lines[index + 1 :]:
                if body.strip() and not body[:1].isspace():
                    break
                block.append(body)
            return "\n".join(block) + "\n"
    raise AssertionError("recipe has no folded command block")


def _tokens(block: str, *, include_slot: bool) -> list[str]:
    lines = []
    for line in block.splitlines():
        stripped = line.strip()
        if stripped == "{extra_args}":
            if include_slot:
                lines.append("")
            continue
        lines.append(stripped)
    # `>` folding: one space between non-empty lines, nothing for an empty one.
    folded = " ".join(part for part in lines if part)
    return shlex.split(folded)


class ExtraArgsSlotTests(unittest.TestCase):
    def test_every_ab_arm_declares_the_slot_exactly_once(self) -> None:
        for rel in ARMS:
            with self.subTest(arm=rel):
                text = (REPO / rel).read_text(encoding="utf-8")
                block = _command_block(text)
                self.assertEqual(block.count("{extra_args}"), 1)
                self.assertRegex(text, r"(?m)^  extra_args: \"\"$")

    def test_an_empty_slot_is_inert(self) -> None:
        """Shipped default vs the command without the slot line: same argv."""
        for rel in ARMS:
            with self.subTest(arm=rel):
                block = _command_block((REPO / rel).read_text(encoding="utf-8"))
                self.assertEqual(_tokens(block, include_slot=True), _tokens(block, include_slot=False))
                self.assertNotIn("{extra_args}", _tokens(block, include_slot=True))

    def test_one_flag_rides_the_slot(self) -> None:
        """A non-empty value adds exactly the tokens it names."""
        block = _command_block((REPO / ARMS[0]).read_text(encoding="utf-8"))
        base = _tokens(block, include_slot=True)
        rendered = block.replace("{extra_args}", "--disable-cuda-graph")
        self.assertEqual(
            _tokens(rendered, include_slot=True), [*base, "--disable-cuda-graph"]
        )


if __name__ == "__main__":
    unittest.main()
