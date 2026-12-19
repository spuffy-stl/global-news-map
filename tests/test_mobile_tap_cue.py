"""SMA-1010: on touch, story cards must look tappable without hover.

The SMA-566 headline cue only fired on :hover, which touch never has, so
mobile click_story/session ran at about half of desktop's. These tests pin
the mobile-only rules inside the max-width: 900px block and check that the
desktop rest state is unchanged.

Run: python -m unittest discover -s tests -t .
"""
import os
import re
import unittest

from app import main


def _css():
    with open(os.path.join(main.STATIC_DIR, "style.css"), encoding="utf-8") as f:
        return f.read()


def _mobile_block(css):
    start = css.index("@media (max-width: 900px) {")
    depth, i = 0, css.index("{", start)
    while True:
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[start:i + 1]
        i += 1


def _rule(block, selector):
    m = re.search(r"(?:^|[\s}])" + re.escape(selector) + r"\s*\{([^}]*)\}", block)
    return m.group(1) if m else None


class MobileTapCueTest(unittest.TestCase):
    def setUp(self):
        self.css = _css()
        self.mobile = _mobile_block(self.css)

    def test_headline_cue_visible_at_rest_on_mobile(self):
        rule = _rule(self.mobile, ".story h3 a")
        self.assertIsNotNone(rule)
        self.assertIn("var(--accent)", rule)
        self.assertIn("underline", rule)

    def test_cta_is_44px_full_width_button(self):
        rule = _rule(self.mobile, ".story-cta a")
        self.assertIsNotNone(rule)
        self.assertIn("min-height: 44px", rule)
        self.assertIn("display: flex", rule)
        self.assertIn("justify-content: center", rule)
        self.assertIn("background:", rule)
        self.assertIn("border:", rule)

    def test_card_has_pressed_state_without_layout_shift(self):
        rule = _rule(self.mobile, ".story:active")
        self.assertIsNotNone(rule)
        self.assertIn("border-color", rule)
        self.assertNotIn("transform", rule)

    def test_desktop_rest_state_unchanged(self):
        desktop = self.css.replace(self.mobile, "")
        self.assertIn("text-decoration: none", _rule(desktop, ".story h3 a"))
        self.assertIn("min-height: 32px", _rule(desktop, ".story-cta a"))
        self.assertIsNone(_rule(desktop, ".story:active"))


if __name__ == "__main__":
    unittest.main()
