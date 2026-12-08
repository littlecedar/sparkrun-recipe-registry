# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guard the chat-content contract of the Mistral multimodal embed mod.

`texts_of()` joins one lane chat conversation (a message list) into one text.
A chat client may send a message's content as an OpenAI part list instead of a
string; the pre-fix branch did `str(content)` and embedded the Python repr as
if it were text. Text parts now flatten to their text, an image/video part (no
tower in this arm) is rejected with a 400 rather than embedded, and plain
strings still join as before.

Stdlib only: server.py imports torch/transformers, so `texts_of()` is sliced
out of the source and exec'd instead of imported.
"""
from __future__ import annotations

import unittest
from pathlib import Path

SERVER = (Path(__file__).resolve().parent.parent
          / "recipes/embed/mods/mistral-multimodal-embed-server/server.py")
PRE_FIX_BRANCH = (
    '    if all(isinstance(item, dict) and "role" in item for item in value):\n'
    '        return ["\\n".join(str(item.get("content", "")) for item in value)]\n'
)


def load_texts_of(source: str):
    start = source.index("def texts_of(")
    end = source.index("def encode(")
    namespace: dict = {}
    exec(compile(source[start:end], "texts_of.py", "exec"), namespace)
    return namespace["texts_of"]


def pre_fix(source: str) -> str:
    """server.py with the role-message branch reverted to its pre-fix line."""
    start = source.index("\n    if all(isinstance(item, dict)") + 1
    end = source.index("\n    texts: list[str] = []") + 1
    return source[:start] + PRE_FIX_BRANCH + source[end:]


source = SERVER.read_text(encoding="utf-8")
texts_of = load_texts_of(source)


def parts(*texts: str) -> list[dict]:
    return [{"type": "text", "text": text} for text in texts]


class ChatContentTest(unittest.TestCase):
    def test_text_parts_yield_their_text(self):
        messages = [
            {"role": "system", "content": "Represent the user's input."},
            {"role": "user", "content": parts("a windmill ", "at dusk")},
        ]
        self.assertEqual(
            ["Represent the user's input.\na windmill at dusk"],
            texts_of(messages),
        )

    def test_strings_join_as_before(self):
        messages = [
            {"role": "system", "content": "Represent the user's input."},
            {"role": "user", "content": "a windmill at dusk"},
        ]
        self.assertEqual(
            ["Represent the user's input.\na windmill at dusk"],
            texts_of(messages),
        )

    def test_image_part_is_rejected_not_embedded(self):
        messages = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}},
            {"type": "text", "text": "a windmill at dusk"},
        ]}]
        with self.assertRaisesRegex(
            ValueError, "image/video parts are not wired in this arm"
        ):
            texts_of(messages)


class NegativeControls(unittest.TestCase):
    """A guard that cannot fail proves nothing: revert it and watch it fail."""

    def setUp(self):
        self.pre = load_texts_of(pre_fix(source))

    def test_pre_fix_embeds_the_repr(self):
        result = self.pre([{"role": "user", "content": parts("a windmill")}])
        self.assertNotEqual(["a windmill"], result)
        self.assertIn("{'type': 'text'", result[0])

    def test_pre_fix_embeds_the_image_part(self):
        messages = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}},
            {"type": "text", "text": "a windmill"},
        ]}]
        self.assertIn("image_url", self.pre(messages)[0])


if __name__ == "__main__":
    unittest.main()
