"""SMA-1049: daily "World in 5 headlines" page at /world-in-5.

Offline: page handlers are called directly against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from starlette.requests import Request

from app import config, db, main

# (continent, region, country, source) — 7 countries across 5 continents,
# two of them doubled up so diversity picking has something to skip.
ROWS = [
    ("europe", "western-europe", "France", "Le Monde"),
    ("europe", "western-europe", "France", "Libération"),
    ("europe", "western-europe", "Germany", "Der Spiegel"),
    ("asia-pacific", "east-asia", "Japan", "NHK"),
    ("asia-pacific", "east-asia", "Japan", "Asahi"),
    ("africa", "west-africa", "Nigeria", "Punch"),
    ("latin-america", "south-america", "Brazil", "Folha"),
    ("north-america", "northern-america", "Canada", "CBC"),
    ("asia-pacific", "southeast-asia", "Cambodia", "Khmer Times"),
]


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [], "query_string": b""})


class WorldIn5Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH, config.TRANSLATION_ENABLED,
                       config.GA_MEASUREMENT_ID)
        config.DATA_DIR = self.tmp
        config.TRANSLATION_ENABLED = False
        config.GA_MEASUREMENT_ID = ""
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        main._home_cache.clear()

    def tearDown(self):
        (config.DATA_DIR, db.DB_PATH, config.TRANSLATION_ENABLED,
         config.GA_MEASUREMENT_ID) = self._saved
        main._home_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed(self, rows=ROWS):
        now = datetime.now(timezone.utc)
        for i, (cont, region, country, source) in enumerate(rows):
            db.upsert_headline(cont, region, country, f"{country} headline {i}",
                               f"Summary {i} for {country}.",
                               f"https://example.com/{i}", source,
                               (now - timedelta(minutes=10 * i)).isoformat())

    def _page(self):
        resp = main.world_in_5()
        self.assertEqual(resp.status_code, 200)
        return resp.body.decode("utf-8")

    def test_renders_five_diverse_headlines_with_date(self):
        self._seed()
        page = self._page()
        items = re.findall(r'<li class="w5-item">', page)
        self.assertEqual(len(items), 5)
        date_line = datetime.now(timezone.utc).strftime("%A, %B %-d, %Y")
        self.assertIn(date_line, page)
        countries = re.findall(r'class="w5-country" href="/country/([a-z-]+)"', page)
        self.assertEqual(len(countries), 5)
        self.assertEqual(len(set(countries)), 5)  # one per country
        # Five distinct continents are available, so all five are used.
        self.assertCountEqual(
            countries, ["france", "japan", "nigeria", "brazil", "canada"])
        # Rank, outbound link, source, relative time, summary.
        for rank in range(1, 6):
            self.assertIn(f'aria-hidden="true">{rank}</span>', page)
        self.assertIn('href="https://example.com/0" target="_blank" rel="noopener"', page)
        self.assertIn("Le Monde", page)
        self.assertIn("<time datetime=", page)
        self.assertIn('<p class="w5-summary">Summary 0 for France.</p>', page)

    def test_head_tags_share_and_cta(self):
        self._seed()
        page = self._page()
        self.assertIn('<link rel="canonical" href="https://globalnewsmap.net/world-in-5">', page)
        self.assertIn('<meta property="og:url" content="https://globalnewsmap.net/world-in-5">', page)
        self.assertIn('<meta name="description"', page)
        self.assertRegex(page, r"<title>The world in 5 headlines — [A-Z][a-z]+ \d+, \d{4}")
        self.assertIn('id="w5Share"', page)
        self.assertIn("navigator.share", page)
        self.assertIn("navigator.clipboard", page)
        self.assertIn('class="w5-cta-map" href="/"', page)
        self.assertIn("Follow", page)

    def test_ga_events_and_guard(self):
        self._seed()
        page = self._page()
        self.assertNotIn("googletagmanager", page)  # GA unset: no tag
        self.assertIn('ga("world5_view"', page)
        self.assertIn('ga("world5_share"', page)
        self.assertIn('ga("world5_country_click"', page)
        self.assertIn('typeof window.gtag === "function"', page)
        config.GA_MEASUREMENT_ID = "G-TEST123"
        self.assertIn("googletagmanager.com/gtag/js?id=G-TEST123", self._page())

    def test_escapes_headline_text(self):
        db.upsert_headline("europe", "western-europe", "France", '<script>alert(1)</script> & "x"',
                           "<b>bold</b>", "https://example.com/x?a=1&b=2", "<Src>",
                           datetime.now(timezone.utc).isoformat())
        page = self._page()
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp;", page)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", page)
        self.assertIn("&lt;Src&gt;", page)
        self.assertIn('href="https://example.com/x?a=1&amp;b=2"', page)

    def test_fewer_than_five(self):
        self._seed(ROWS[:2])  # two French stories
        page = self._page()
        self.assertEqual(len(re.findall(r'<li class="w5-item">', page)), 2)
        self.assertIn("Only a few fresh headlines", page)

    def test_empty_state(self):
        page = self._page()
        self.assertNotIn('<li class="w5-item">', page)
        self.assertIn("No fresh headlines yet", page)
        self.assertIn(datetime.now(timezone.utc).strftime("%A, %B %-d, %Y"), page)

    def test_db_error_never_500s(self):
        saved = db.get_top_headlines

        def boom(*a, **kw):
            raise RuntimeError("db down")

        db.get_top_headlines = boom
        try:
            page = self._page()
        finally:
            db.get_top_headlines = saved
        self.assertIn("No fresh headlines yet", page)

    def test_pick_prefers_country_then_continent_diversity(self):
        pool = [
            {"country": "A", "continent": "x"}, {"country": "A", "continent": "x"},
            {"country": "B", "continent": "x"}, {"country": "C", "continent": "y"},
            {"country": "C", "continent": "y"}, {"country": "D", "continent": "y"},
        ]
        picked = main._pick_world5(pool, 4)
        # Pass 1: A (x), C (y). Pass 2: B, D. Pool order kept.
        self.assertEqual([p["country"] for p in picked], ["A", "B", "C", "D"])
        # Short on countries: backfill with repeats rather than show fewer.
        self.assertEqual(len(main._pick_world5(pool[:2], 5)), 2)
        self.assertEqual(len(main._pick_world5(pool, 6)), 6)

    def test_linked_from_homepage_top_and_sitemap(self):
        self._seed()
        home = main.index(_request("/")).body.decode("utf-8")
        self.assertIn('id="world5Link" class="world5-link" href="/world-in-5"', home)
        self.assertIn('<a href="/world-in-5">', home)  # SSR panel link
        top = main.top_stories().body.decode("utf-8")
        self.assertIn('href="/world-in-5"', top)
        sitemap = main.sitemap().body.decode("utf-8")
        self.assertIn("<loc>https://globalnewsmap.net/world-in-5</loc>", sitemap)

    def _teaser(self, home):
        m = re.search(r'<section id="world5Teaser".*?</section>', home, re.S)
        self.assertIsNotNone(m, "homepage has no World in 5 teaser")
        return m.group(0)

    def test_homepage_teaser_shows_same_five_linking_to_countries(self):
        # SMA-1117: SSR teaser with the /world-in-5 selection, each headline
        # a real link to its country page, the heading a link to /world-in-5.
        self._seed()
        home = main.index(_request("/")).body.decode("utf-8")
        teaser = self._teaser(home)
        self.assertRegex(teaser, r'<h2 id="world5TeaserHead"><a href="/world-in-5"[^>]*>📰 World in 5')
        links = re.findall(r'<li><a href="/country/([a-z-]+)"', teaser)
        page = self._page()
        self.assertEqual(links, re.findall(
            r'class="w5-country" href="/country/([a-z-]+)" data-country="[^"]*">[^<]*</a> ·', page))
        self.assertCountEqual(links, ["france", "japan", "nigeria", "brazil", "canada"])
        for title in re.findall(r'<h2><a href="[^"]*" target="_blank" rel="noopener">([^<]*)</a>', page):
            self.assertIn(f'<span class="w5t-title">{title}</span>', teaser)
        # Between the strips and the map, inside the map column.
        col = home[home.find('<section class="map-col">'):]
        self.assertLess(col.find('id="followStrip"'), col.find('id="world5Teaser"'))
        self.assertLess(col.find('id="world5Teaser"'), col.find('class="map-wrap"'))
        self.assertLess(home.find('id="trendingStrip"'), home.find('id="world5Teaser"'))
        # Click measurement (read by ga_report, SMA-1065 drift guard).
        js = open(os.path.join(main.STATIC_DIR, "app.js"), encoding="utf-8").read()
        self.assertIn('trackEvent("world5_teaser_click"', js)

    def test_homepage_teaser_absent_without_headlines(self):
        home = main.index(_request("/")).body.decode("utf-8")
        self.assertNotIn('id="world5Teaser"', home)
        self.assertIn('id="world5Link"', home)  # header link stays
        saved = db.get_top_headlines
        db.get_top_headlines = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db down"))
        main._home_cache.clear()
        try:
            home = main.index(_request("/")).body.decode("utf-8")
        finally:
            db.get_top_headlines = saved
        self.assertNotIn('id="world5Teaser"', home)

    def test_homepage_teaser_escapes_text(self):
        db.upsert_headline("europe", "western-europe", "France", '<img src=x onerror=1> & "q"',
                           "", "https://example.com/x", "Src",
                           datetime.now(timezone.utc).isoformat())
        teaser = self._teaser(main.index(_request("/")).body.decode("utf-8"))
        self.assertNotIn("<img src=x", teaser)
        self.assertIn("&lt;img src=x onerror=1&gt; &amp; &quot;q&quot;", teaser)


if __name__ == "__main__":
    unittest.main()
