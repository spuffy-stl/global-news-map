"""SMA-1076: share/expand affordances visible at rest (story cards and
/world-in-5); SMA-997: the search box never opens to nothing on focus.

Offline: static asset assertions + the /world-in-5 handler against a
throwaway SQLite file (fixtures from test_world_in_5).

Run: python -m unittest discover -s tests -t .
"""
import os
import re
import unittest

from app import i18n, main
from tests.test_world_in_5 import WorldIn5Test

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "app", "static")


def _read(name):
    with open(os.path.join(STATIC, name), encoding="utf-8") as f:
        return f.read()


def _rule(css, selector):
    """Body of the first top-level rule whose selector is exactly `selector`."""
    m = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return m.group(1) if m else ""


class StoryCardAffordanceTest(unittest.TestCase):
    def setUp(self):
        self.css = _read("style.css")

    def test_share_pill_visible_at_rest(self):
        rule = _rule(self.css, ".story-share")
        self.assertIn("color: var(--accent)", rule)  # not the muted grey
        self.assertIn("min-height: 40px", rule)
        self.assertIn(".story-share { min-height: 44px;", self.css)  # mobile

    def test_expand_label_names_the_action(self):
        self.assertEqual(i18n.t("en", "summary_toggle"), "Show summary")
        self.assertIn("color: var(--accent)", _rule(self.css, ".story-expand"))
        card = main._summary_expander({"id": 1, "title": "T", "summary": "Longer summary.",
                                       "country": "France"})
        self.assertIn('<span class="story-expand-label">Show summary</span>', card)
        self.assertIn("story-expand-chevron", card)

    def test_share_keeps_native_sheet_and_event_names(self):
        js = _read("app.js")
        self.assertIn("navigator.share(", js)
        self.assertIn("navigator.clipboard.writeText(url)", js)
        self.assertIn('trackEvent("share_story"', js)
        self.assertIn('trackEvent("expand_summary"', js)


class World5AffordanceTest(unittest.TestCase):
    # Borrow the fixture plumbing without re-running WorldIn5Test's tests.
    setUp, tearDown = WorldIn5Test.setUp, WorldIn5Test.tearDown
    _seed, _page = WorldIn5Test._seed, WorldIn5Test._page

    def test_end_of_list_share_and_country_links(self):
        self._seed()
        page = self._page()
        self.assertIn('id="w5Share" class="w5-btn w5-share" type="button" data-w5-share="top"', page)
        self.assertIn('data-w5-share="end">↗ Share today\'s five</button>', page)
        self.assertLess(page.index('class="w5-list"'), page.index('data-w5-share="end"'))
        more = re.findall(r'class="w5-country w5-more" href="/country/([a-z-]+)" '
                          r'data-country="[^"]+">More from [^<]+ →</a>', page)
        self.assertEqual(len(more), 5)
        self.assertIn(".w5-more { display: inline-flex; align-items: center; min-height: 44px;", page)
        # One handler for both buttons; same event name, placement param.
        self.assertIn('querySelectorAll("[data-w5-share]")', page)
        self.assertIn('ga("world5_share", { method: method, placement: placement })', page)
        self.assertIn("navigator.share", page)
        self.assertIn('closest("a.w5-country")', page)  # More links fire world5_country_click

    def test_no_share_end_without_items(self):
        page = self._page()
        self.assertNotIn('data-w5-share="end"', page)
        self.assertIn('data-w5-share="top"', page)


class SearchFocusTest(unittest.TestCase):
    def setUp(self):
        self.js = _read("app.js")

    def _fn(self, name):
        start = self.js.index("function " + name + "(")
        return self.js[start:self.js.index("\n  }\n", start)]

    def test_focus_before_index_shows_loading_not_nothing(self):
        home = self._fn("renderSearchHome")
        guard = home[home.index("if (!searchIndex.length)"):]
        guard = guard[:guard.index("return;")]
        self.assertIn("Loading places…", guard)
        self.assertNotIn("closeSearch()", guard)

    def test_index_build_repaints_open_box(self):
        self.assertIn("document.activeElement === searchInput", self._fn("searchRefreshIfFocused"))
        self.assertIn("buildSearchIndex(); drawNav(); searchRefreshIfFocused();", self.js)
        self.assertIn("if (!hadIndex) searchRefreshIfFocused();", self.js)

    def test_hint_copy_and_tap_targets(self):
        self.assertIn('class="search-hint">Tap a country to jump there', self._fn("renderSearchHome"))
        css = _read("style.css")
        self.assertIn(".search-hint {", css)
        self.assertIn(".search-item { min-height: 44px; }", css)

    def test_touch_placeholder_drops_shortcut_hint(self):
        self.assertIn('matchMedia("(pointer: coarse)")', self.js)
        self.assertIn("( / )", _read("index.html"))  # desktop keeps it
        self.assertTrue(re.search(r"\.replace\(/\\s\*\\\( \\/ \\\)\\s\*\$/", self.js))

    def test_event_names_unchanged(self):
        for ev in ("search_focus", "search_country", "search_story", "search_no_results"):
            self.assertIn('trackEvent("%s"' % ev, self.js)


if __name__ == "__main__":
    unittest.main()
