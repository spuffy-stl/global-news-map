"""SMA-1062: sitemap <lastmod> is per page — a country's newest headline,
a region's newest country — not one global timestamp on every URL."""
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from unittest import mock

from app import config, db, main
from tests.test_ranking import _DBCase

NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def _place(country):
    return next((c["slug"], r["slug"]) for c, r, ct in config.iter_countries()
                if ct["name"] == country)


def _seed(country, hours, n, published=True):
    cont, region = _place(country)
    when = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    db.upsert_headline(cont, region, country, "%s story %d" % (country, n),
                       "Summary.", "https://example.com/%s/%d" % (country, n),
                       "Src %d" % n, when if published else None)
    return when


class SitemapLastmodTest(_DBCase):
    def setUp(self):
        super().setUp()
        db.init_db()

    def sitemap(self):
        body = main.sitemap().body.decode("utf-8")
        root = ET.fromstring(body)  # valid XML
        return {u.find(NS + "loc").text.replace("https://globalnewsmap.net", ""):
                u.find(NS + "lastmod").text for u in root.findall(NS + "url")}

    def test_lastmod_differs_per_country_and_region(self):
        fr_new = _seed("France", 2, 1)
        _seed("France", 10, 2)
        de = _seed("Germany", 5, 3)
        jp = _seed("Japan", 20, 4)
        urls = self.sitemap()
        glob = db.get_status()["last_fetched"]
        self.assertEqual(urls["/country/france"], fr_new)
        self.assertEqual(urls["/country/germany"], de)
        self.assertEqual(urls["/country/japan"], jp)
        self.assertEqual(len({urls["/country/france"], urls["/country/germany"],
                              urls["/country/japan"]}), 3)
        # Region = its newest country.
        self.assertEqual(urls["/region/" + _place("France")[1]], fr_new)
        self.assertEqual(urls["/region/" + _place("Japan")[1]], jp)
        if _place("Germany")[1] != _place("France")[1]:
            self.assertEqual(urls["/region/" + _place("Germany")[1]], de)
        # Hub pages keep the global latest fetch.
        for path in ("/", "/top", "/world-in-5"):
            self.assertEqual(urls[path], glob)
        for value in urls.values():
            self.assertRegex(value, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?\+00:00$")

    def test_undated_story_uses_fetched_at(self):
        _seed("France", 0, 1, published=False)
        urls = self.sitemap()
        self.assertEqual(urls["/country/france"], db.get_status()["last_fetched"])

    def test_same_url_set(self):
        _seed("France", 2, 1)
        _seed("Japan", 3, 2)
        paths = set(self.sitemap())
        self.assertEqual(paths, {"/", "/top", "/world-in-5", "/country/france",
                                 "/country/japan", "/region/" + _place("France")[1],
                                 "/region/" + _place("Japan")[1]})

    def test_fallback_to_global_when_no_headlines(self):
        # A listed country with no lastmod entry (e.g. a race between the
        # two queries) falls back to the global latest.
        _seed("France", 2, 1)
        with mock.patch.object(db, "get_country_lastmod", return_value={}):
            urls = self.sitemap()
        glob = db.get_status()["last_fetched"]
        self.assertEqual(urls["/country/france"], glob)
        self.assertEqual(urls["/region/" + _place("France")[1]], glob)

    def test_never_after_global_latest(self):
        # published_at may sit up to 1h ahead (SMA-693 horizon).
        ahead = _seed("France", -0.5, 1)
        urls = self.sitemap()
        glob = db.get_status()["last_fetched"]
        self.assertLess(glob, ahead)
        self.assertEqual(urls["/country/france"], glob)

    def test_empty_db(self):
        urls = self.sitemap()
        self.assertEqual(set(urls), {"/", "/top", "/world-in-5"})
        self.assertEqual(len(set(urls.values())), 1)
        self.assertTrue(re.match(r"^\d{4}-\d\d-\d\dT", urls["/"]))
