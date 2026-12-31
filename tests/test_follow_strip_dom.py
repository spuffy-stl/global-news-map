"""SMA-1103: the followed-countries strip renders on return visits.

follow_strip_shown was 0/7d although follows were landing: the strip only
rendered from loadWorldHeadlines (the homepage world view), while every
real follow — and ~70% of sessions — landed on /country/* pages. These
tests boot the real app/static/app.js in node against a stub DOM
(tests/js/follow_strip_harness.js) with a seeded gnm_follows entry, so the
strip's behaviour is exercised, not just its source text.

Skipped when node is not installed.

Run: python -m unittest discover -s tests -t .
"""
import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_JS = os.path.join(ROOT, "app", "static", "app.js")
HARNESS = os.path.join(ROOT, "tests", "js", "follow_strip_harness.js")
NODE = shutil.which("node")

NIGERIA = [
    {"title": "Lagos rail line opens <b>today</b>", "published_at": "2026-12-31T06:00:00+00:00"},
    {"title": "Older Abuja story", "published_at": "2026-12-30T06:00:00+00:00"},
]


def boot(**scenario):
    out = subprocess.run([NODE, HARNESS, APP_JS, json.dumps(scenario)],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "node not installed")
class FollowStripDomTest(unittest.TestCase):
    def _assert_strip(self, r, level):
        self.assertEqual(r["errors"], [])
        self.assertFalse(r["hidden"], "strip stayed hidden with a followed country")
        # One tap to the country page, latest (newest-first) headline shown, escaped.
        self.assertIn('<a href="/country/nigeria" data-country="Nigeria"', r["html"])
        self.assertIn('class="fs-headline"', r["html"])
        self.assertIn("Lagos rail line opens &lt;b&gt;today&lt;/b&gt;", r["html"])
        self.assertNotIn("Older Abuja story", r["html"])
        shown = [e for e in r["events"] if e["name"] == "follow_strip_shown"]
        self.assertEqual(len(shown), 1, r["events"])
        self.assertEqual(shown[0]["params"], {"count": 1, "level": level, "via": "load"})
        # The headline fetch carries no &lang= (no translation spend, SMA-926).
        fetch = [u for u in r["fetches"] if u.startswith("/api/headlines?country=Nigeria")]
        self.assertEqual(fetch, ["/api/headlines?country=Nigeria&limit=50"])

    def test_strip_renders_on_country_page_return(self):
        r = boot(path="/country/nigeria", initialCountry="Nigeria",
                 follows=["Nigeria"], headlines={"Nigeria": NIGERIA})
        self._assert_strip(r, "country")

    def test_strip_renders_on_homepage_return(self):
        r = boot(path="/", follows=["Nigeria"], headlines={"Nigeria": NIGERIA})
        self._assert_strip(r, "world")

    def test_strip_renders_on_region_page_return(self):
        r = boot(path="/region/west-africa", follows=["Nigeria"], headlines={"Nigeria": NIGERIA})
        self._assert_strip(r, "region")

    def test_no_follows_keeps_strip_hidden_and_silent(self):
        for path in ("/", "/country/nigeria"):
            r = boot(path=path, follows=[], headlines={"Nigeria": NIGERIA})
            self.assertEqual(r["errors"], [])
            self.assertTrue(r["hidden"], path)
            self.assertEqual(r["html"], "")
            self.assertNotIn("follow_strip_shown", [e["name"] for e in r["events"]])
            self.assertFalse(any(u.startswith("/api/headlines?country=") for u in r["fetches"]))

    def test_country_without_stories_says_so(self):
        r = boot(path="/", follows=["Nigeria"], headlines={})
        self.assertFalse(r["hidden"])
        self.assertIn('<span class="fs-headline">No stories yet</span>', r["html"])


class FollowStripSourceTest(unittest.TestCase):
    """Wiring that the stub DOM cannot click through."""

    def setUp(self):
        with open(APP_JS, encoding="utf-8") as f:
            self.js = f.read()

    def test_click_fires_follow_strip_click(self):
        handler = re.search(r'followStrip\.addEventListener\("click", function \(e\) \{(.*?)\n  \}\);',
                            self.js, re.S).group(1)
        self.assertIn('trackEvent("follow_strip_click", fsParams)', handler)
        self.assertIn("selectCountry(admin, true)", handler)

    def test_follow_repaints_strip_immediately(self):
        toggle = re.search(r"function toggleFollow\(via\) \{(.*?)\n  \}", self.js, re.S).group(1)
        self.assertIn('renderFollowStrip("follow")', toggle)

    def test_headline_line_is_height_reserved(self):
        # No layout shift when the headline arrives: the line has a fixed
        # height from the first (placeholder) render.
        with open(os.path.join(ROOT, "app", "static", "style.css"), encoding="utf-8") as f:
            css = f.read()
        self.assertRegex(css, r"\.follow-strip \.fs-headline \{[^}]*height: 1\.35em")
        self.assertRegex(css, r"\.follow-strip li a \{[^}]*min-height: 44px")
        self.assertIn('esc(latest == null ? "…"', self.js)


if __name__ == "__main__":
    unittest.main()
