"""Accessibility floors for the operator board CSS, computed with the stdlib only."""

from __future__ import annotations

from pathlib import Path
import re
import unittest

CSS_PATH = Path(__file__).parents[1] / "autofactory" / "web" / "static" / "app.css"
BACKGROUNDS = ("--bg", "--panel", "--card")
TEXT_TOKENS = ("--text", "--muted", "--accent", "--ok", "--warn", "--err", "--trouble")
WCAG_TEXT = 4.5
WCAG_BODY = 7.0
WCAG_NON_TEXT = 3.0
REM_PX = 16.0

FLOORS = {
    ".card-title": 18.0,
    ".card-kicker": 12.0,
    ".card-ask": 16.0,
    ".progress-label": 13.0,
    ".card-fields": 14.0,
    ".card-summary": 14.0,
    ".card-why": 14.0,
    ".card-evidence": 14.0,
    ".card-estimates": 14.0,
    ".card-note": 14.0,
    ".meta": 12.0,
    ".badge": 12.0,
    ".pill": 12.0,
    ".graph-node-meta": 12.0,
    ".graph-node-holder": 12.0,
    ".graph-action-text": 12.0,
    ".graph-node-title": 14.0,
    ".graph-node-state": 13.0,
    ".event-row": 13.0,
    ".run-row": 13.0,
}


def _css() -> str:
    return CSS_PATH.read_text(encoding="utf-8")


def _rules(css: str) -> list[tuple[list[str], str]]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    rows = []
    for selector_list, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        selectors = [part.strip() for part in selector_list.split(",") if part.strip()]
        rows.append((selectors, body))
    return rows


def _root_tokens(css: str) -> dict[str, str]:
    root = re.search(r":root\s*\{([^}]*)\}", css)
    assert root is not None, "app.css has no :root block"
    tokens = {}
    for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", root.group(1)):
        tokens[name] = value.strip()
    return tokens


def _color(value: str) -> tuple[float, float, float]:
    text = value.strip().lower()
    if re.fullmatch(r"#[0-9a-f]{3}", text):
        text = "#" + "".join(ch * 2 for ch in text[1:])
    match = re.fullmatch(r"#([0-9a-f]{6})", text)
    if not match:
        raise AssertionError(f"not a hex colour: {value!r}")
    digits = match.group(1)
    return tuple(int(digits[index : index + 2], 16) / 255.0 for index in (0, 2, 4))  # type: ignore[return-value]


def _luminance(rgb: tuple[float, float, float]) -> float:
    def channel(component: float) -> float:
        return component / 12.92 if component <= 0.04045 else ((component + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(component) for component in rgb)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(first: str, second: str) -> float:
    low, high = sorted((_luminance(_color(first)), _luminance(_color(second))))
    return (high + 0.05) / (low + 0.05)


def _font_px(value: str) -> float:
    match = re.fullmatch(r"([0-9.]+)(rem|px|em)", value.strip())
    assert match is not None, f"unparsable font-size: {value!r}"
    size = float(match.group(1))
    return size * REM_PX if match.group(2) in {"rem", "em"} else size


def _size_for(css: str, selector: str) -> float:
    sizes = []
    for selectors, body in _rules(css):
        if selector not in selectors:
            continue
        match = re.search(r"font-size\s*:\s*([^;]+)", body)
        if match:
            sizes.append(_font_px(match.group(1)))
    assert sizes, f"no font-size rule for {selector}"
    return sizes[-1]


class CardAccessibilityTests(unittest.TestCase):
    def test_root_declares_dark_color_scheme_and_tokens(self) -> None:
        tokens = _root_tokens(_css())
        self.assertIn("color-scheme", re.search(r":root\s*\{([^}]*)\}", _css()).group(1))  # type: ignore[union-attr]
        self.assertRegex(_css(), r":root\s*\{[^}]*color-scheme\s*:\s*dark")
        for name in (*TEXT_TOKENS, "--border", *BACKGROUNDS):
            self.assertIn(name, tokens)

    def test_contrast_ratios(self) -> None:
        tokens = _root_tokens(_css())
        backgrounds = {name: tokens[name] for name in BACKGROUNDS}
        for token in TEXT_TOKENS:
            for background in backgrounds.values():
                ratio = contrast(tokens[token], background)
                self.assertGreaterEqual(
                    ratio,
                    WCAG_TEXT,
                    f"{token} on background is {ratio:.2f}:1, below {WCAG_TEXT}",
                )
        for background in backgrounds.values():
            ratio = contrast(tokens["--text"], background)
            self.assertGreaterEqual(ratio, WCAG_BODY, f"body text is {ratio:.2f}:1")
            border = contrast(tokens["--border"], background)
            self.assertGreaterEqual(border, WCAG_NON_TEXT, f"border is {border:.2f}:1")

    def test_every_font_size_is_at_least_12px(self) -> None:
        for selectors, body in _rules(_css()):
            for value in re.findall(r"font-size\s*:\s*([^;]+)", body):
                self.assertGreaterEqual(
                    _font_px(value), 12.0, f"{', '.join(selectors)} uses {value.strip()}"
                )

    def test_named_font_floors(self) -> None:
        css = _css()
        for selector, floor in FLOORS.items():
            with self.subTest(selector=selector):
                self.assertGreaterEqual(_size_for(css, selector), floor, selector)

    def test_focus_is_visible_and_unclobbered(self) -> None:
        css = _css()
        self.assertRegex(
            css, r":focus-visible\s*\{[^}]*outline\s*:\s*3px solid var\(--accent\)"
        )
        self.assertNotRegex(css, r"outline\s*:\s*(none|0)\b")

    def test_no_group_opacity_on_graph_nodes(self) -> None:
        for selectors, body in _rules(_css()):
            if any(".graph-node.is-muted" in selector for selector in selectors):
                self.assertNotRegex(
                    body,
                    r"(^|;)\s*opacity\s*:",
                    "muted state must dim the card, not the whole group",
                )


if __name__ == "__main__":
    unittest.main()
