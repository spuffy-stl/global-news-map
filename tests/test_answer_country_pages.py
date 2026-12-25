"""SMA-1048: answer-shaped country pages — question heading, extractive lead,
linked "5 things" list, freshness stamp, WebPage/ItemList JSON-LD graph and
a labelled "More news nearby" block.

Offline: page handlers are called directly against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import json
import os
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from starlette.requests import Request

from app import config, db, main

SLUG = "south-africa"
SOURCES = ["News24", "Daily Maverick", "IOL"]  # South Africa has 3 configured


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [], "query_string": b""})


def _section(page):
    m = re.search(r'<section class="answer-summary".*?</section>', page, re.S)
    assert m, "answer-summary section missing"
    return m.group(0)


def _jsonld(page):
    blocks = re.findall(r'<script type="application/ld\+json">\n(.*?)\n</script>', page, re.S)
    assert len(blocks) == 1, blocks
    return json.loads(blocks[0])


class AnswerCountryPageTest(unittest.TestCase):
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

    def _seed(self, n, country="South Africa", region="southern-africa", title=None):
        now = datetime.now(timezone.utc)
        for i in range(n):
            db.upsert_headline("africa", region, country,
                               title or f"{country} headline {i}", f"Summary {i}.",
                               f"https://example.com/{main.country_slug(country)}/{i}",
                               SOURCES[i % len(SOURCES)],
                               (now - timedelta(hours=i)).isoformat())

    def _page(self, slug=SLUG):
        resp = main.country_page(slug, _request("/country/" + slug))
        self.assertEqual(resp.status_code, 200)
        return resp.body.decode("utf-8")

    def test_full_page_has_answer_block(self):
        self._seed(8)
        page = self._page()
        section = _section(page)
        self.assertIn(
            '<h2 class="answer-heading" id="answer-heading">'
            "What\u2019s happening in South Africa today?</h2>", section)
        lead = re.search(r'<p class="answer-lead">(.*?)</p>', section).group(1)
        today = datetime.now(timezone.utc).strftime("%B %-d, %Y")
        self.assertIn(f"As of {today}, the Global News Map has 8 fresh stories for "
                      "South Africa (Southern Africa) from its 3 tracked local news outlets.",
                      lead)
        self.assertIn("The latest headline is \u201cSouth Africa headline 0\u201d from News24.", lead)
        # Exactly five linked headlines, newest first, each with its outlet.
        links = re.findall(r'<li class="answer-item"><a href="([^"]+)" target="_blank" '
                           r'rel="noopener">([^<]+)</a> <span class="answer-source">'
                           r'\u2014 ([^<]+)</span></li>', section)
        self.assertEqual(len(links), 5)
        self.assertEqual(links[0], ("https://example.com/south-africa/0",
                                    "South Africa headline 0", "News24"))
        self.assertEqual([t for _, t, _ in links],
                         [f"South Africa headline {i}" for i in range(5)])
        self.assertIn('<ol class="answer-list">', section)
        # Machine-readable freshness stamp; no "0 top stories"-style copy.
        self.assertRegex(section, r'<p class="freshness">Headlines updated <time datetime="'
                                  r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00">')
        self.assertNotIn("noindex", page)

    def test_jsonld_graph(self):
        self._seed(3)
        page = self._page()
        data = _jsonld(page)
        self.assertEqual(data["@context"], "https://schema.org")
        by_type = {n["@type"]: n for n in data["@graph"]}
        self.assertEqual(set(by_type), {"WebPage", "WebSite", "ItemList"})
        wp = by_type["WebPage"]
        self.assertEqual(wp["url"], "https://globalnewsmap.net/country/south-africa")
        self.assertEqual(wp["name"], "What\u2019s happening in South Africa today?")
        self.assertTrue(wp["description"].startswith("As of "))
        self.assertIn("3 fresh stories for South Africa", wp["description"])
        self.assertEqual(wp["about"], {"@type": "Country", "name": "South Africa"})
        self.assertEqual(wp["isPartOf"], {"@id": by_type["WebSite"]["@id"]})
        self.assertEqual(wp["mainEntity"], {"@id": by_type["ItemList"]["@id"]})
        stamp = re.search(r'Headlines updated <time datetime="([^"]+)"', page).group(1)
        self.assertEqual(wp["dateModified"], stamp)
        il = by_type["ItemList"]
        self.assertEqual(il["numberOfItems"], 3)
        first = il["itemListElement"][0]
        self.assertEqual(first["position"], 1)
        self.assertEqual(first["item"]["@type"], "NewsArticle")
        self.assertEqual(first["item"]["headline"], "South Africa headline 0")
        self.assertEqual(first["item"]["url"], "https://example.com/south-africa/0")
        self.assertEqual(first["item"]["publisher"], {"@type": "Organization", "name": "News24"})
        self.assertIn("datePublished", first["item"])

    def test_empty_country_is_graceful_and_noindexed(self):
        page = self._page()
        section = _section(page)
        self.assertIn("What\u2019s happening in South Africa today?", section)
        self.assertIn("there are no fresh headlines for South Africa (Southern Africa)", section)
        self.assertNotIn("<ol", section)
        self.assertNotIn("<li", section)
        self.assertNotRegex(page, r"\b0 (top|fresh) stor")
        self.assertNotIn("Headlines updated", section)
        self.assertIn('<meta name="robots" content="noindex">', page)
        data = _jsonld(page)
        types = [n["@type"] for n in data["@graph"]]
        self.assertEqual(types, ["WebPage", "WebSite"])
        self.assertNotIn("mainEntity", data["@graph"][0])
        self.assertNotIn("dateModified", data["@graph"][0])

    def test_thin_country_lists_exactly_what_exists(self):
        self._seed(1)
        section = _section(self._page())
        self.assertEqual(section.count('<li class="answer-item">'), 1)
        self.assertIn("has 1 fresh story for South Africa", section)
        self.assertIn("from 1 of its 3 tracked local news outlets", section)
        self.assertNotIn("1 fresh stories", section)

    def test_four_items_lists_four(self):
        self._seed(4)
        section = _section(self._page())
        self.assertEqual(section.count('<li class="answer-item">'), 4)
        self.assertIn("4 fresh stories", section)

    def test_newest_published_shown_only_when_it_differs(self):
        # Published 3h before fetch: both stamps shown, published one is real.
        published = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0)
        db.upsert_headline("africa", "southern-africa", "South Africa", "Old-ish", "",
                           "https://example.com/x", "News24", published.isoformat())
        section = _section(self._page())
        self.assertIn('Newest headline published <time datetime="'
                      + published.isoformat() + '">', section)
        self.assertIn("Headlines updated <time", section)

    def test_hostile_headline_is_escaped(self):
        evil = 'Evil </script><script>alert("x")</script> & \'quote\''
        db.upsert_headline("africa", "southern-africa", "South Africa", evil, "",
                           'https://example.com/a?b="c"&d=<e>', '<b>Src</b>',
                           datetime.now(timezone.utc).isoformat())
        page = self._page()
        section = _section(page)
        body = page.split("</head>", 1)[1]
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<b>Src</b>", body)
        self.assertIn("Evil &lt;/script&gt;&lt;script&gt;alert(&quot;x&quot;)", section)
        # The stored URL is percent-encoded; the href is attribute-escaped.
        self.assertIn('href="https://example.com/a?b=%22c%22&amp;d=%3Ce%3E"', section)
        self.assertIn("&lt;b&gt;Src&lt;/b&gt;", section)
        # JSON-LD stays valid and cannot close its <script> early.
        raw = re.search(r'<script type="application/ld\+json">\n(.*?)\n</script>', page, re.S).group(1)
        self.assertNotIn("</", raw)
        data = json.loads(raw)
        il = [n for n in data["@graph"] if n["@type"] == "ItemList"][0]
        self.assertEqual(il["itemListElement"][0]["item"]["headline"], evil)

    def test_jsonld_escapes_comment_open(self):
        evil = "Sneaky <!--<script> headline"
        db.upsert_headline("africa", "southern-africa", "South Africa", evil, "",
                           "https://example.com/c", "News24",
                           datetime.now(timezone.utc).isoformat())
        page = self._page()
        raw = re.search(r'<script type="application/ld\+json">\n(.*?)\n</script>', page, re.S).group(1)
        self.assertNotIn("<!--", raw)
        self.assertIn(evil, json.dumps(json.loads(raw), ensure_ascii=False))

    def test_labelled_nearby_links(self):
        self._seed(2)
        self._seed(1, country="Botswana")
        self._seed(1, country="Namibia")
        page = self._page()
        nav = re.search(r'<nav class="country-nav".*?</nav>', page, re.S).group(0)
        self.assertIn('<div class="neighbors" role="group" aria-labelledby="nearby-label">', nav)
        self.assertIn('id="nearby-label">More news nearby in Southern Africa:</span>', nav)
        self.assertIn('<a class="crumb" href="/country/botswana">Botswana</a>', nav)
        self.assertIn('<a class="crumb" href="/country/namibia">Namibia</a>', nav)
        self.assertIn('<a class="crumb" href="/region/southern-africa">All Southern Africa news →</a>', nav)
        # Zero-coverage neighbors and the page's own country are not linked.
        self.assertNotIn('href="/country/angola"', nav)
        self.assertNotIn('href="/country/south-africa"', nav)
        # One neighbor list on the page (no duplicate strip).
        self.assertEqual(page.count('id="nearby-label"'), 1)

    def test_summary_updates_with_headlines(self):
        self._seed(1)
        self.assertIn("1 fresh story", _section(self._page()))
        self._seed(3)  # re-seeds headline 0 (same url, deduped) + 2 new
        db.upsert_headline("africa", "southern-africa", "South Africa", "Brand new", "",
                           "https://example.com/new", "IOL", datetime.now(timezone.utc).isoformat())
        section = _section(self._page())
        self.assertIn("4 fresh stories", section)
        self.assertIn("Brand new", section)

    def test_region_jsonld_unchanged_shape(self):
        self._seed(2)
        page = main.region_page("southern-africa", _request("/region/southern-africa")).body.decode()
        data = _jsonld(page)
        self.assertEqual(data["@type"], "ItemList")
        self.assertNotIn("@graph", data)
        self.assertIn("dateModified", data)
        self.assertNotIn("answer-heading", page)

    def test_no_llm_imports(self):
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        for needle in ("anthropic", "openai", "google.generativeai", "genai"):
            self.assertNotIn("import " + needle, src)


if __name__ == "__main__":
    unittest.main()
