"""SMA-1050: expandable summary under headlines on country pages — the
SSR card expander (/country/<slug>), its app.js twin + delegated handler,
graceful absence, and the expand_summary analytics event.

Offline: ASGI scopes against a throwaway SQLite file (see
tests/test_head_requests.py). Run: python -m unittest discover -s tests -t .
"""
import os
import re
import unittest

from app import i18n, main, sessions
from tests.test_head_requests import _call
from tests.test_story_share import _DBTest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _cards(body):
    return re.findall(r'<article class="story".*?</article>', body, re.S)


class CountryPageExpanderTest(_DBTest):
    def page(self, path="/country/cambodia"):
        status, _, body = _call("GET", path)
        self.assertEqual(status, 200)
        return body.decode()

    def test_expander_and_summary_rendered_collapsed(self):
        sid = self.add(summary="Residents return home after the river crested.")
        cards = _cards(self.page())
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertIn('class="story-expand" data-expand-summary', card)
        self.assertIn('aria-expanded="false"', card)
        self.assertIn(f'aria-controls="sum-{sid}"', card)
        self.assertIn('data-expand-country="Cambodia"', card)
        self.assertIn('<span class="story-expand-label">Show summary</span>', card)
        # Summary text ships in the HTML (crawlable), hidden until expanded.
        self.assertIn(
            f'<p class="story-expand-body" id="sum-{sid}" hidden>'
            "Residents return home after the river crested.</p>", card)
        # Expander sits between the headline and the CTA row; the old
        # always-visible summary paragraph is gone on country cards.
        self.assertLess(card.index("</h3>"), card.index("story-expand"))
        self.assertLess(card.index("story-expand-body"), card.index("story-cta"))
        self.assertNotIn("<p>Residents", card)

    def test_no_expander_without_usable_summary(self):
        self.add(summary="", url="https://example.kh/a/1")
        self.add(summary="   \n ", url="https://example.kh/a/2", title="Second story here")
        self.add(summary="Third Story  Here", url="https://example.kh/a/3", title="third story here")
        body = self.page()
        self.assertEqual(len(_cards(body)), 3)
        self.assertNotIn("story-expand", body)
        self.assertNotIn("data-expand-summary", body)

    def test_summary_is_escaped(self):
        self.add(summary='<script>alert("x")</script> & more')
        card = _cards(self.page())[0]
        self.assertNotIn("<script>alert", card)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; more", card)

    def test_answer_classes_kept(self):
        self.add()
        body = self.page()
        for cls in ("answer-heading", "answer-lead", "answer-list", "answer-item"):
            self.assertIn(cls, body)

    def test_region_cards_unchanged(self):
        self.add(summary="Residents return home.")
        body = self.page("/region/southeast-asia")
        self.assertNotIn("data-expand-summary", body)
        self.assertIn("<p>Residents return home.</p>", body)


class SummaryHelpersTest(unittest.TestCase):
    def test_usable_summary(self):
        u = main._usable_summary
        self.assertEqual(u({"summary": None, "title": "T"}), "")
        self.assertEqual(u({"summary": "  ", "title": "T"}), "")
        self.assertEqual(u({"summary": "Same  title", "title": "same title"}), "")
        self.assertEqual(u({"summary": "Hola", "title": "x", "title_translated": "hola"}), "")
        self.assertEqual(u({"summary": " Real context. ", "title": "T"}), "Real context.")

    def test_id_fallback_without_story_id(self):
        out = main._summary_expander({"summary": "Ctx", "title": "T", "url": "https://a/b"})
        rid = re.search(r'aria-controls="([^"]+)"', out).group(1)
        self.assertIn(f'id="{rid}"', out)

    def test_label_localized_for_every_locale(self):
        for lang, table in i18n.STRINGS.items():
            self.assertTrue(table.get("summary_toggle"), lang)
        out = main._summary_expander({"id": 1, "summary": "Ctx", "title": "T"}, "es")
        self.assertIn(">Resumen</span>", out)


class ExpanderJsTest(unittest.TestCase):
    js = _read("app", "static", "app.js")

    def test_js_card_mirrors_ssr_markup(self):
        for frag in ('class="story-expand" data-expand-summary aria-expanded="false" aria-controls="',
                     'class="story-expand-label"', 'class="story-expand-chevron" aria-hidden="true"',
                     'class="story-expand-body" id="', '" hidden>',
                     'tr("summary_toggle", "Show summary")'):
            self.assertIn(frag, self.js)
        self.assertIn('level === "country" ? summaryExpanderHTML(s)', self.js)
        # Feed text goes through esc(), never raw.
        self.assertIn("esc(sum)", self.js)

    def test_delegated_handler_fires_on_expand_only(self):
        m = re.search(r'closest\("\[data-expand-summary\]"\).*?\n  \}\);', self.js, re.S)
        self.assertIsNotNone(m)
        handler = m.group(0)
        self.assertIn('aria-expanded', handler)
        self.assertIn("body.hidden = !open", handler)
        self.assertLess(handler.index("if (!open) return;"), handler.index('trackEvent("expand_summary"'))
        for prop in ("level:", "source:", "country:", "story:"):
            self.assertIn(prop, handler)
        self.assertNotIn("window.open", handler)

    def test_whole_card_handler_skips_buttons(self):
        # The expander is a <button>: the SMA-566 card handler bails on it,
        # so expanding never opens the story nor fires click_story.
        self.assertIn('if (e.target.closest("a") || e.target.closest("button")) return;', self.js)
        self.assertIn('<button type="button" class="story-expand"', self.js)

    def test_css_tap_target_and_chevron(self):
        css = _read("app", "static", "style.css")
        block = css[css.index(".story-expand {"):]
        self.assertIn("min-height: 44px", block[:block.index("}")])
        self.assertIn('.story-expand[aria-expanded="true"] .story-expand-chevron', css)
        self.assertIn(".story p.story-expand-body[hidden] { display: none; }", css)


class ExpandSummaryEventTest(unittest.TestCase):
    def test_allowlisted_with_props(self):
        self.assertIn("expand_summary", sessions.EVENTS)
        self.assertIn("expand_summary", sessions.INTERACTION_EVENTS)
        parsed = sessions.parse_event({
            "session_id": "a" * 32, "event": "expand_summary",
            "props": {"level": "country", "source": "Khmer Times", "country": "Cambodia",
                      "story": "https://example.kh/a/1"},
        })
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[2], {"level": "country", "source": "Khmer Times",
                                     "country": "Cambodia", "story": "https://example.kh/a/1"})


if __name__ == "__main__":
    unittest.main()
